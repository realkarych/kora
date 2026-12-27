import json
import subprocess
import sys
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.action_status import RunActionsRoute
from kora.api.application import create_application
from kora.api.bound_inbox import BoundInboxRoutes
from kora.api.installed_worker import installed_worker_profile
from kora.client.transport import INBOX_RESPONSE_BYTES
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token, approval_request, node_instance, wait
from kora.db.types import canonical_json
from kora.engine.repair_plan import review_form
from kora.ir.cost import RunCost
from kora.ir.json import JsonObject
from kora.models.inbox import BoundInboxReview
from kora.models.run_events import PAGE_BYTES
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.inbox import BoundApprovalItem
from tests.api.run_read_support import token
from tests.api.support import RequestIds, api_capture
from tests.api.test_action_status import SHA, save_created_action, seed_actions
from tests.cli.process import kora
from tests.cli.test_outcome_pilot import EXAMPLE
from tests.client.support import running_app
from tests.db.seed import SHARED_GENERATOR, START
from tests.ir.test_cost_models import model_payload, run_payload
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]

RUN = "run_" + "1" * 26
URL = "https://github.com/acme/checkout/pull/201"
DESTINATION: JsonObject = {
    "mode": "github",
    "owner": "acme",
    "repository": "checkout",
    "repository_id": "1",
    "base_branch": "main",
    "app_id": "10",
    "installation_id": "11",
    "bot_account_id": "12",
}


def approval(
    run_id: str = RUN,
    *,
    destination: JsonObject | None = DESTINATION,
    paths: tuple[str, ...] = ("tests/test_checkout.py",),
    commit: str = SHA,
    changes: dict[str, object] | None = None,
) -> BoundInboxReview:
    form = review_form("Publish?", "private-diff", "private-before", "private-after")
    if destination is not None:
        form["destination"] = destination
    gates = {
        "repair." + key: "b" * 64
        for key in ("initiator", "check", "original", "replacement", "proposal")
    }
    gates["repair.form"] = sha256(canonical_json(form).encode()).hexdigest()
    for name in ("diff", "baseline", "verification"):
        gates["repair." + name] = sha256(str(form[name]).encode()).hexdigest()
    item = BoundApprovalItem.model_validate(
        {
            "id": "1" * 26,
            "run_id": run_id,
            "graph_version_id": "gv_" + "3" * 26,
            "step": "review",
            "channel": "inbox",
            "status": "approved",
            "deadline": None,
            "context_artifact_version_id": "4" * 26,
            "bound_commit_sha": SHA,
            "bound_digests": gates,
            "observed_head_sha": SHA,
            "cost_digest": None,
            "target_ref": {
                "repo": "local",
                "branch": "kora/review/" + run_id.removeprefix("run_"),
                "commit": commit,
                "base_commit": "b" * 40,
                "changed_paths": list(paths),
                "diff_stat": "private-stat",
                "pushed_by": {
                    "provider_instance": "kora-local",
                    "stable_id": "kora-local-candidate",
                    "kind": "local_service",
                    "display_name": "local",
                },
            },
            "form": form,
            **(changes or {}),
        }
    )
    return BoundInboxReview(item=item, revision=item.revision(), cost=None)


def transfer(
    directory: Path,
    saved: bytes,
    run: str = RUN,
    repo: str = "1",
    sha: str = SHA,
    *,
    simulation: bool = False,
    inbox: bytes | None = None,
    flags: tuple[str, ...] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    if flags is None:
        if simulation:
            flags = ("--simulation",)
        else:
            path = directory / "private-inbox.json"
            path.write_bytes(
                approval().model_dump_json().encode() if inbox is None else inbox
            )
            flags = ("--bound-inbox", str(path))
    return subprocess.run(
        [sys.executable, "-I", "-B", EXAMPLE / "first_pr.py", run, repo, sha, *flags],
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
    namespace, run, _, approvals = await seed_actions(database)
    reviewer = "local-reviewer-credential"
    user = await token(database, namespace, reviewer, transcripts=True)
    await save_created_action(database, approvals)
    item = approval(run, destination={**DESTINATION, "repository": "repo"}).item
    assert item.target_ref is not None
    async with database.transaction() as writer:
        await writer.execute(
            update(api_token).where(api_token.c.id == user).values(approve=True)
        )
        approved = approval_request.c.id == approvals[0]
        approved_node = select(approval_request.c.node_instance_id).where(approved)
        timer = select(approval_request.c.wait_id).where(approved).scalar_subquery()
        observation = await writer.scalar(
            select(wait.c.observation).where(wait.c.id == timer)
        )
        assert isinstance(observation, dict)
        await writer.execute(
            update(approval_request)
            .where(approved)
            .values(form=item.form, bound_digests=item.bound_digests)
        )
        await writer.execute(
            update(wait)
            .where(wait.c.id == timer)
            .values(
                observation={
                    **observation,
                    "gate_digests": item.bound_digests,
                    "current": {
                        "ref": item.target_ref.model_dump(mode="json"),
                        "bound_commit_sha": SHA,
                        "gate_digests": item.bound_digests,
                    },
                }
            )
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == approved_node.scalar_subquery())
            .values(node_path="review")
        )
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == approvals[1])
            .values(status="rejected")
        )
    clock = AuthorityClock()
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_actions=RunActionsRoute(database, clock),
        bound_inbox=BoundInboxRoutes(database, clock, SHARED_GENERATOR, profile.limits),
    )
    async with running_app(app) as origin:
        env = {"KORA_URL": origin, "KORA_TOKEN": reviewer}
        saved = await kora(["actions", run, "--namespace", "default", "--json"], env)
        review = await kora(
            ["bound-inbox", approvals[0], "--namespace", "default", "--json"], env
        )

    result = transfer(private, saved.stdout, run, inbox=review.stdout)

    assert saved.code == review.code == result.returncode == 0
    assert saved.stderr == review.stderr == result.stderr == b""
    assert result.stdout == b"42\n"
    assert list(private.iterdir()) == [private / "private-inbox.json"]
    assert (private / "private-inbox.json").read_bytes() == review.stdout


def action(**changes: object) -> dict[str, object]:
    return {
        "approval_id": "1" * 26,
        "node_instance_id": "node_" + "2" * 26,
        "step": "review",
        "action_kind": "draft_change_request",
        "status": "created",
        "reason": "draft_created",
        "confirmed_draft": True,
        "external_id": "1",
        "number": 201,
        "bound_commit_sha": SHA,
        "observed_head_sha": SHA,
        "url": URL,
        "error_class": None,
        "observed_at": START.isoformat(),
        **changes,
    }


def page(*items: dict[str, object], cursor: str | None = None) -> bytes:
    return json.dumps(
        dict(run_id=RUN, items=items, observed_at=START.isoformat(), next_cursor=cursor)
    ).encode()


def test_reconciled_creation_can_confirm_one_checkout_draft(tmp_path: Path) -> None:
    saved = page(action(status="reconciled", reason="reconciled_after_unknown"))

    result = transfer(tmp_path, saved)

    assert result.returncode == 0
    assert result.stdout == b"201\n"
    assert result.stderr == b""


@pytest.mark.parametrize("reason", ["draft_observed", "preexisting_draft"])
def test_general_lookup_cannot_establish_team_publication(
    tmp_path: Path, reason: str
) -> None:
    observed = action(status="observed", reason=reason)
    exercise = page({**observed, "url": None})

    result = transfer(tmp_path, page(observed))
    simulated = transfer(tmp_path, exercise, simulation=True)

    assert result.returncode == 2
    assert not result.stdout
    assert simulated.returncode == 0
    assert simulated.stdout == b"201\n"
    assert b"Simulation only" in simulated.stderr


@pytest.mark.parametrize("simulation", [False, True])
def test_only_explicit_simulation_can_use_a_fictitious_number(
    tmp_path: Path, simulation: bool
) -> None:
    saved = page(action(url=None))

    result = transfer(tmp_path, saved, simulation=simulation)

    assert result.returncode == (0 if simulation else 2)
    assert result.stdout == (b"201\n" if simulation else b"")
    assert 0 < len(result.stderr) < 128


def test_reconciled_simulation_checks_the_approved_head(tmp_path: Path) -> None:
    saved = page(
        action(status="reconciled", reason="reconciled_after_unknown", url=None)
    )

    matched = transfer(tmp_path, saved, simulation=True)
    moved = transfer(tmp_path, saved, sha="b" * 40, simulation=True)

    assert matched.returncode == 0
    assert matched.stdout == b"201\n"
    assert moved.returncode == 2
    assert not moved.stdout


def test_simulation_cannot_take_a_published_number(tmp_path: Path) -> None:
    saved = page(action())

    result = transfer(tmp_path, saved, simulation=True)

    assert result.returncode == 2
    assert not result.stdout


@pytest.mark.parametrize("step", ["review_learning", "review[0]", "propose"])
@pytest.mark.parametrize("simulation", [False, True])
def test_another_step_cannot_count_as_checkout_review(
    tmp_path: Path, step: str, simulation: bool
) -> None:
    saved = page(action(step=step, url=None if simulation else URL))

    result = transfer(tmp_path, saved, simulation=simulation)

    assert result.returncode == 2
    assert not result.stdout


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
        page(
            action(),
            action(approval_id="2" * 26, number=202, url=URL.replace("201", "202")),
        ),
        page(action(), action(approval_id="2" * 26, external_id="2")),
        page(
            action(
                status="unknown",
                reason="create_timeout",
                confirmed_draft=None,
                number=None,
                external_id=None,
                url=None,
            )
        ),
        page(
            action(
                status="pending_dispatch",
                reason=None,
                confirmed_draft=None,
                number=None,
                external_id=None,
                url=None,
            )
        ),
        page(
            action(
                status="refused",
                reason="change_request_not_open",
                confirmed_draft=False,
                url=None,
            )
        ),
        page(action(reason="draft_not_confirmed")),
        page(action(reason="draft_observed")),
        page(action(reason=None)),
        page(action(observed_head_sha="b" * 40)),
        page(action(observed_at=(START + timedelta(seconds=1)).isoformat())),
        page(action(number=None)),
        page(
            action(
                number=1_000_000_000,
                url="https://github.com/acme/checkout/pull/1000000000",
            )
        ),
        page(action(confirmed_draft=1)),
        page(action(url="https://github.com/private/repo/pull/202")),
        page(action(url="https://example.org/private/repo/pull/201")),
        page(action(url="https://github.com/private/repo/pull/201?token=private")),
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
        "wrong-host",
        "private-query",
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


@pytest.mark.parametrize(
    "paths",
    [
        ("examples/flaky-test/review.py",),
        ("tests/test_checkout.py", "examples/flaky-test/review.py"),
        ("tests/test_checkout.py.bak",),
    ],
)
def test_shared_review_step_cannot_identify_a_checkout_repair(
    tmp_path: Path, paths: tuple[str, ...]
) -> None:
    saved = page(action())
    inbox = approval(paths=paths).model_dump_json().encode()

    result = transfer(tmp_path, saved, inbox=inbox)

    assert result.returncode == 2
    assert not result.stdout
    assert b"private" not in result.stderr


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "2" * 26},
        {"step": "propose"},
        {"channel": "other"},
        {"status": "pending"},
        {"status": "rejected"},
        {"status": "invalidated"},
        {"bound_commit_sha": "b" * 40},
        {"observed_head_sha": None},
        {"observed_head_sha": "b" * 40},
        {"target_ref": None},
        {"bound_digests": {}},
        {"cost_digest": "c" * 64},
    ],
)
def test_review_must_corroborate_the_approved_action(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    saved = page(action())
    inbox = approval(changes=changes).model_dump_json().encode()

    result = transfer(tmp_path, saved, inbox=inbox)

    assert result.returncode == 2
    assert not result.stdout
    assert b"private" not in result.stderr


def test_only_the_cost_snapshot_bound_to_the_review_can_confirm_the_draft(
    tmp_path: Path,
) -> None:
    def priced(amount: str) -> RunCost:
        price = {"usd_estimate": amount, "known_usd_estimate": amount}
        return RunCost.model_validate(
            run_payload(
                as_of=START,
                observed_at=START,
                models=[model_payload(input_tokens=100, **price)],
                **price,
            )
        )

    saved = page(action())
    cost = priced("1.25")
    digest = sha256(cost.model_dump_json().encode()).hexdigest()
    review = approval(changes={"cost_digest": digest})
    original = review.model_copy(update={"cost": cost})
    replaced = review.model_copy(update={"cost": priced("0.25")})

    matched = transfer(tmp_path, saved, inbox=original.model_dump_json().encode())
    changed = transfer(tmp_path, saved, inbox=replaced.model_dump_json().encode())

    assert matched.returncode == 0
    assert matched.stdout == b"201\n"
    assert not matched.stderr
    assert changed.returncode == 2
    assert not changed.stdout
    assert 0 < len(changed.stderr) < 128
    assert b"0.25" not in changed.stderr


@pytest.mark.parametrize(
    "destination",
    [
        None,
        {},
        {**DESTINATION, "mode": "simulation"},
        {**DESTINATION, "repository_id": "2"},
        {**DESTINATION, "repository_id": "01"},
        {**DESTINATION, "repository_id": 1},
        {**DESTINATION, "owner": "other"},
        {**DESTINATION, "repository": "other"},
        {key: value for key, value in DESTINATION.items() if key != "installation_id"},
    ],
)
def test_real_draft_needs_the_exact_approved_destination(
    tmp_path: Path, destination: JsonObject | None
) -> None:
    saved = page(action())
    inbox = approval(destination=destination).model_dump_json().encode()

    result = transfer(tmp_path, saved, inbox=inbox)

    assert result.returncode == 2
    assert not result.stdout
    assert b"private" not in result.stderr


@pytest.mark.parametrize(
    "flags",
    [
        (),
        ("--bound-inbox",),
        ("--bound-inbox", "private-missing.json"),
        ("--bound-inbox", "."),
        ("--simulation", "--bound-inbox", "private.json"),
    ],
)
def test_missing_or_conflicting_review_options_fail_closed(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    saved = page(action())

    result = transfer(tmp_path, saved, flags=flags)

    assert result.returncode == 2
    assert not result.stdout
    assert 0 < len(result.stderr) < 128
    assert b"private" not in result.stderr


@pytest.mark.parametrize(
    "inbox",
    [
        b"",
        b'{"items":[],"next_cursor":null}',
        b" " * (INBOX_RESPONSE_BYTES + 1),
        b'{"item":"private",' + approval().model_dump_json().encode()[1:],
        approval("run_" + "2" * 26).model_dump_json().encode(),
        approval(commit="b" * 40).model_dump_json().encode(),
        approval().model_copy(update={"revision": "f" * 64}).model_dump_json().encode(),
        approval().model_dump_json().replace("private-diff", "changed").encode(),
        approval()
        .model_dump_json()
        .replace("tests/test_checkout.py", "../private")
        .encode(),
    ],
    ids=[
        "empty",
        "list",
        "oversized",
        "duplicate",
        "run",
        "target",
        "revision",
        "stale",
        "invalid-path",
    ],
)
def test_bad_review_files_keep_details_private(tmp_path: Path, inbox: bytes) -> None:
    saved = page(action())

    result = transfer(tmp_path, saved, inbox=inbox)

    assert result.returncode == 2
    assert not result.stdout
    assert 0 < len(result.stderr) < 128
    assert b"private" not in result.stderr
