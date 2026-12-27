import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import team_membership
from kora.models.action_status import ExternalActionPage
from kora.models.inbox import BoundInboxReview
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.repair_publisher import Source
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.cli.test_flaky_publisher import BRANCH, TARGET, Simulation, running
from tests.cli.test_flaky_verifier import Server, verifier
from tests.cli.test_rehearsal import EXAMPLES
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.github_host import NUMBER
from tests.team_authorization.test_local_repair import Practice, pending, practice_flow
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "preparer",
    "signer",
    "storage_dir",
    "verifier",
]


@dataclass(frozen=True)
class Stand:
    practice: Practice
    remote: Simulation
    review: BoundInboxReview

    async def decide(self, decision: str, status: int = 200) -> None:
        run = self.practice.run
        result = await run.browser.post(
            f"{PUBLIC}/{self.review.item.id}/respond",
            headers=run.viewer,
            json={"decision": decision, "revision": self.review.revision},
        )
        assert result.status_code == status, result.text

    async def actions(self) -> ExternalActionPage:
        run = self.practice.run
        page = await run.browser.get(
            f"/api/v1/namespaces/default/runs/{run.run_id}/actions", headers=run.viewer
        )
        assert page.status_code == 200, page.text
        return ExternalActionPage.model_validate_json(page.content)


@pytest_asyncio.fixture
async def stand(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
) -> AsyncGenerator[Stand]:
    home = tmp_path / "home"
    home.mkdir()
    hosts: list[Simulation] = []
    async with AsyncExitStack() as services:

        async def configure(directory: Path, base: str, path: str) -> str:
            source = Source(
                repo="checkout",
                base_commit=base,
                commit=base,
                branch=BRANCH,
                path=path,
                diff_sha256="0" * 64,
                replacement_sha256="0" * 64,
                approval_id="0" * 26,
                revision="0" * 64,
            )
            host, publisher = await services.enter_async_context(
                running(tmp_path, simulation=Simulation(directory, source, home))
            )
            hosts.append(host)
            return json.dumps(
                {
                    "target": TARGET.model_dump(mode="json"),
                    "socket": str(publisher.path),
                }
            )

        p = await services.enter_async_context(
            practice_flow(
                case,
                preparer,
                client,
                signer,
                storage_dir,
                verifier,
                tmp_path,
                labelled=True,
                publisher=configure,
            )
        )
        review = await pending(p.run)
        item = review.item
        ref = item.target_ref
        assert ref is not None
        assert item.form["destination"] == {
            name: str(value) for name, value in TARGET.model_dump(mode="json").items()
        }
        assert "draft PR" in str(item.form["question"])
        (sim,) = hosts
        sim.bind(
            Source(
                repo=ref.repo,
                base_commit=ref.base_commit,
                commit=ref.commit,
                branch=ref.branch,
                path=ref.changed_paths[0],
                diff_sha256=item.bound_digests["repair.diff"],
                replacement_sha256=item.bound_digests["repair.replacement"],
                approval_id=item.id,
                revision=review.revision,
            ),
            home,
        )
        assert not sim.reads
        assert not sim.writes
        yield Stand(p, sim, review)


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize(
    "fault", ["", "lost", "failed", "wrong_bot", "ref_lost", "base_moved"]
)
async def test_one_approved_change_one_draft_even_after_a_lost_response(
    stand: Stand, fault: str, tmp_path: Path
) -> None:
    p, sim = stand.practice, stand.remote
    sim.fault = fault
    await stand.decide("approve")
    await stand.decide("approve", 409)
    assert not sim.writes

    for _ in range(4):
        await p.settle()
    status = await p.settle()
    page = await stand.actions()
    transfer = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            EXAMPLES / "outcomes/first_pr.py",
            p.run.run_id,
            str(TARGET.repository_id),
            sim.source.commit,
        ],
        cwd=tmp_path,
        capture_output=True,
        input=page.model_dump_json().encode(),
        timeout=15,
        check=False,
        env={"HOME": str(tmp_path), "PATH": ""},
    )

    assert status == "succeeded"
    (action,) = page.items
    assert action.bound_commit_sha == sim.source.commit
    assert action.approval_id == stand.review.item.id
    posts = [body for path, body in sim.writes if path == "/pulls"]
    assert len(posts) == (0 if fault in ("ref_lost", "base_moved") else 1)
    assert sum(path == "/git/refs" for path, _ in sim.writes) <= 1
    if fault in ("", "lost"):
        assert posts[0]["draft"] is True
        assert posts[0]["head"] == sim.source.branch
        assert action.status == ("reconciled" if fault else "created")
        assert action.confirmed_draft is True
        assert action.external_id == str(TARGET.repository_id)
        assert action.number == NUMBER
        assert transfer.returncode == 0, transfer.stderr
        assert transfer.stdout == f"{NUMBER}\n".encode()
    else:
        assert action.status in ("unknown", "refused")
        assert action.confirmed_draft is not True
        assert action.number is None
        assert transfer.returncode == 2
        assert not transfer.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize(
    "event", ["reject", "revoke", "cancel", "after_push", "reviewer_lost"]
)
async def test_publication_rechecks_authority_and_separates_both_writes(
    stand: Stand, event: str
) -> None:
    p, sim = stand.practice, stand.remote
    await stand.decide("reject" if event == "reject" else "approve")
    if event == "after_push":
        assert await p.settle() == "running"
        assert sim.head == sim.source.commit
    if event in ("revoke", "after_push"):
        await p.run.case.enable(p.run.graph_id, False)
    if event == "cancel":
        cancelled = await p.run.cancel()
        assert cancelled.status_code == 200, cancelled.text
    if event == "reviewer_lost":
        async with p.run.case.service.database.transaction() as writer:
            await writer.execute(
                update(team_membership)
                .where(team_membership.c.owner_id == p.run.case.colleague)
                .values(approve=False)
            )

    await p.settle()
    await p.settle()

    assert not [path for path, _ in sim.writes if path == "/pulls"]
    if event != "after_push":
        assert not sim.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_two_schedulers_cannot_race_two_create_calls(stand: Stand) -> None:
    p, sim = stand.practice, stand.remote
    await stand.decide("approve")

    for _ in range(4):
        await asyncio.gather(p.settle(), p.settle())
    page = await stand.actions()

    assert sum(path == "/git/refs" for path, _ in sim.writes) == 1
    assert sum(path == "/pulls" for path, _ in sim.writes) == 1
    assert page.items[0].confirmed_draft
