import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import update

from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import approval_request
from kora.models.run_events import PAGE_BYTES
from tests.api.run_read_support import VIEWER_CREDENTIAL
from tests.api.support import api_capture
from tests.api.test_action_status import (
    SHA,
    application,
    save_created_action,
    seed_actions,
)
from tests.cli.process import kora
from tests.cli.test_outcome_pilot import EXAMPLE
from tests.client.support import running_app
from tests.db.seed import START

__all__ = ["api_capture"]

RUN = "run_" + "1" * 26


def transfer(
    directory: Path, saved: bytes, run: str = RUN, repo: str = "1", sha: str = SHA
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-B", EXAMPLE / "first_pr.py", run, repo, sha],
        input=saved,
        cwd=directory,
        env={"PATH": ""},
        capture_output=True,
        check=False,
        timeout=10,
    )


@pytest.mark.asyncio
async def test_saved_actions_cli_transfers_only_the_draft_number(
    tmp_path: Path, database: Database, api_capture: Capture
) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    _, run, _, approvals = await seed_actions(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == approvals[1])
            .values(status="rejected")
        )
    await save_created_action(database, approvals)
    async with running_app(application(database, api_capture)) as origin:
        saved = await kora(
            ["actions", run, "--namespace", "default", "--json"],
            {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL},
        )

    result = transfer(private, saved.stdout, run)

    assert saved.code == result.returncode == 0
    assert saved.stderr == result.stderr == b""
    assert result.stdout == b"42\n"
    assert not list(private.iterdir())


def action(**changes: object) -> dict[str, object]:
    return {
        "approval_id": "1" * 26,
        "node_instance_id": "node_" + "2" * 26,
        "step": "private-step",
        "action_kind": "draft_change_request",
        "status": "created",
        "reason": "draft_created",
        "confirmed_draft": True,
        "external_id": "1",
        "number": 201,
        "bound_commit_sha": SHA,
        "observed_head_sha": SHA,
        "url": None,
        "error_class": None,
        "observed_at": START.isoformat(),
        **changes,
    }


def page(*items: dict[str, object], cursor: str | None = None) -> bytes:
    return json.dumps(
        dict(run_id=RUN, items=items, observed_at=START.isoformat(), next_cursor=cursor)
    ).encode()


@pytest.mark.parametrize(
    "reason", ["draft_observed", "preexisting_draft", "reconciled_after_unknown"]
)
def test_lookup_can_confirm_one_draft_without_a_url(
    tmp_path: Path, reason: str
) -> None:
    status = "reconciled" if reason == "reconciled_after_unknown" else "observed"
    saved = page(action(status=status, reason=reason))

    result = transfer(tmp_path, saved)

    assert result.returncode == 0
    assert result.stdout == b"201\n"
    assert result.stderr == b""


@pytest.mark.parametrize(
    ("run", "repo", "sha"),
    [
        ("run_" + "2" * 26, "1", SHA),
        (RUN, "2", SHA),
        (RUN, "01", SHA),
        (RUN, "1", "b" * 40),
    ],
)
def test_expected_binding_is_independent_of_the_response(
    tmp_path: Path, run: str, repo: str, sha: str
) -> None:
    saved = page(action())

    result = transfer(tmp_path, saved, run, repo, sha)

    assert result.returncode == 2
    assert not result.stdout
    assert SHA.encode() not in result.stderr


@pytest.mark.parametrize(
    "saved",
    [
        page(),
        page(action(), cursor="private-cursor"),
        page(action(), action(approval_id="2" * 26, number=202)),
        page(action(), action(approval_id="2" * 26, external_id="2")),
        page(
            action(
                status="unknown",
                reason="create_timeout",
                confirmed_draft=None,
                number=None,
                external_id=None,
            )
        ),
        page(
            action(
                status="pending_dispatch",
                reason=None,
                confirmed_draft=None,
                number=None,
                external_id=None,
            )
        ),
        page(
            action(
                status="refused",
                reason="change_request_not_open",
                confirmed_draft=False,
            )
        ),
        page(action(reason="draft_not_confirmed")),
        page(action(reason="draft_observed")),
        page(action(reason=None)),
        page(action(observed_head_sha="b" * 40)),
        page(action(observed_at=(START + timedelta(seconds=1)).isoformat())),
        page(action(number=None)),
        page(action(number=1_000_000_000)),
        page(action(confirmed_draft=1)),
        page(action(url="https://github.com/private/repo/pull/202")),
        page(action(private="private-value")),
        b'{"run_id":"private",' + page(action())[1:],
        b" " * PAGE_BYTES + page(action()),
    ],
    ids=[
        "empty",
        "paginated",
        "two-drafts",
        "second-repository",
        "unknown",
        "pending",
        "closed",
        "not-draft",
        "contradiction",
        "no-reason",
        "changed-head",
        "future-observation",
        "no-number",
        "outside-journal-range",
        "nonboolean",
        "url-disagrees",
        "extra-field",
        "duplicate-key",
        "oversize",
    ],
)
def test_partial_or_conflicting_evidence_emits_no_number(
    tmp_path: Path, saved: bytes
) -> None:
    private = b"private"

    result = transfer(tmp_path, saved)

    assert result.returncode == 2
    assert not result.stdout
    assert 0 < len(result.stderr) < 128
    assert private not in result.stderr
