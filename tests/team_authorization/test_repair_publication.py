import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import team_membership
from kora.engine.repair_plan import (
    DraftIntent,
    DraftOperation,
    DraftPublisher,
    DraftReply,
)
from kora.models.action_status import ExternalActionItem, ExternalActionPage
from kora.models.inbox import BoundInboxReview
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.inbox import BoundApprovalItem
from kora.standalone.repair_publisher import Source
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.cli.test_flaky_publisher import BRANCH, TARGET, Simulation, running
from tests.cli.test_flaky_publisher_app import (
    CREATE,
    LIVE,
    PUBLISH,
    AppHost,
    running_app,
)
from tests.cli.test_flaky_verifier import Server, verifier
from tests.cli.test_rehearsal import EXAMPLES
from tests.plugins.authentication.support import AuthorityClock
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


def checkout_simulation(
    directory: Path, base: str, path: str, home: Path
) -> Simulation:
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
    return Simulation(directory, source, home)


def bind_review(sim: Simulation, review: BoundInboxReview, home: Path) -> None:
    item = review.item
    ref = item.target_ref
    assert ref is not None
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

    async def pilot_number(
        self, directory: Path, page: ExternalActionPage, *, simulation: bool = False
    ) -> subprocess.CompletedProcess[bytes]:
        run = self.practice.run
        if simulation:
            flags = ["--simulation"]
        else:
            response = await run.browser.get(
                f"{PUBLIC}/{self.review.item.id}", headers=run.viewer
            )
            assert response.status_code == 200, response.text
            review = BoundInboxReview.model_validate_json(response.content)
            assert review.item.status == "approved"
            assert review.revision == self.review.revision
            path = directory / "inbox.json"
            path.write_bytes(response.content)
            flags = ["--bound-inbox", str(path)]
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                EXAMPLES / "outcomes/first_pr.py",
                run.run_id,
                str(TARGET.repository_id),
                self.remote.source.commit,
                *flags,
            ],
            cwd=directory,
            capture_output=True,
            input=page.model_dump_json().encode(),
            timeout=15,
            check=False,
            env={"HOME": str(directory), "PATH": ""},
        )


@pytest.fixture
def app_target() -> bool:
    return False


@pytest_asyncio.fixture
async def stand(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
    app_target: bool,
) -> AsyncGenerator[Stand]:
    target = LIVE if app_target else TARGET
    home = tmp_path / "home"
    home.mkdir()
    hosts: list[Simulation] = []
    async with AsyncExitStack() as services:

        async def configure(directory: Path, base: str, path: str) -> str:
            fixture = checkout_simulation(directory, base, path, home)
            host, publisher = await services.enter_async_context(
                running_app(tmp_path, fixture)
                if app_target
                else running(tmp_path, simulation=fixture)
            )
            hosts.append(host)
            return json.dumps(
                {
                    "target": target.model_dump(mode="json"),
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
        assert item.form["destination"] == {
            name: str(value) for name, value in target.model_dump(mode="json").items()
        }
        assert "draft PR" in str(item.form["question"])
        assert ("simulation" not in str(item.form["question"])) == app_target
        (sim,) = hosts
        bind_review(sim, review, home)
        if isinstance(sim, AppHost):
            assert not sim.grants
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
    transfer = await stand.pilot_number(tmp_path, page, simulation=True)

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
        assert b"Simulation only" in transfer.stderr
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
@pytest.mark.parametrize("operation", ["publish", "create"])
async def test_review_deadline_blocks_each_new_write(
    stand: Stand, operation: DraftOperation
) -> None:
    p, sim = stand.practice, stand.remote
    clock = p.run.case.service.clock
    deadline = stand.review.item.deadline
    assert isinstance(clock, AuthorityClock)
    assert deadline is not None
    await stand.decide("approve")
    if operation == "create":
        assert await p.settle() == "running"
        assert sim.head == sim.source.commit
    writes = list(sim.writes)

    clock.moment = deadline
    await p.settle()
    result = await p.settle()

    assert result == "succeeded"
    assert sim.writes == writes
    assert not any(path == "/pulls" for path, _ in writes)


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


def interrupt_after_effect(p: Practice, operation: DraftOperation) -> Practice:
    publisher = p.plan.publisher
    assert publisher is not None
    prepare = publisher.prepare

    def interrupt(item: BoundApprovalItem) -> DraftIntent:
        intent = prepare(item)

        async def send(actual: DraftOperation) -> DraftReply:
            result = await intent.send(actual)
            if actual == operation:
                assert result.status in ("published", "created")
                raise asyncio.CancelledError
            return result

        return replace(intent, send=send)

    plan = replace(p.plan, publisher=DraftPublisher(publisher.destination, interrupt))
    return replace(p, team=replace(p.team, repair=plan))


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize("operation", ["publish", "create"])
async def test_recovery_after_external_write_before_saving_response(
    stand: Stand, operation: DraftOperation
) -> None:
    p, sim = stand.practice, stand.remote
    service = p.run.case.service
    assert isinstance(service.clock, AuthorityClock)
    disturbed = interrupt_after_effect(p, operation)
    await stand.decide("approve")
    if operation == "create":
        assert await p.settle() == "running"

    with pytest.raises(asyncio.CancelledError):
        await disturbed.settle()
    before = await stand.actions()
    progress = await p.settle()
    service.clock.moment += timedelta(minutes=2)
    await p.settle()
    result = await p.settle()
    after = await stand.actions()

    assert progress == "running"
    assert result == "succeeded"
    assert before.items[0].status == "unknown"
    assert before.items[0].number is None
    assert sum(path == "/git/refs" for path, _ in sim.writes) == 1
    assert sum(path == "/pulls" for path, _ in sim.writes) == int(operation == "create")
    if operation == "publish":
        assert after.items[0].status == "unknown"
        assert after.items[0].number is None
    else:
        assert after.items[0].status == "reconciled"
        assert after.items[0].number == NUMBER
    assert after.items[0].url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize("refuse_lookup", [True, False])
async def test_shutdown_and_timeout_preserve_one_chance_to_reconcile(
    stand: Stand, refuse_lookup: bool
) -> None:
    p, sim = stand.practice, stand.remote
    clock = p.run.case.service.clock
    publisher = p.plan.publisher
    assert isinstance(clock, AuthorityClock)
    assert publisher is not None
    prepare = publisher.prepare
    calls: list[DraftOperation] = []
    stopping = asyncio.Event()

    def wrap(item: BoundApprovalItem) -> DraftIntent:
        intent = prepare(item)
        stopping.set()

        async def send(operation: DraftOperation) -> DraftReply:
            calls.append(operation)
            if operation == "lookup" and refuse_lookup:
                return DraftReply("refused")
            reply = await intent.send(operation)
            if operation == "create":
                assert reply.status == "created"
                raise TimeoutError
            return reply

        return replace(intent, send=send)

    plan = replace(p.plan, publisher=replace(publisher, prepare=wrap))
    worker = replace(p, team=replace(p.team, repair=plan))
    await stand.decide("approve")

    await worker.settle(stopped=stopping.is_set)
    initial = await stand.actions()
    await worker.settle()
    await worker.settle()
    clock.moment += timedelta(seconds=59)
    await worker.settle()
    before = list(calls)
    clock.moment += timedelta(seconds=1)
    stopping.clear()
    await worker.settle(stopped=stopping.is_set)
    interrupted = list(calls)
    await worker.settle()
    result = await worker.settle()
    page = await stand.actions()

    assert initial.items[0].status == "pending_dispatch"
    assert before == interrupted == ["publish", "create"]
    assert calls == ["publish", "create", "lookup"]
    assert sum(path == "/pulls" for path, _ in sim.writes) == 1
    assert result == "succeeded"
    (action,) = page.items
    assert isinstance(action, ExternalActionItem)
    if refuse_lookup:
        assert action.status == "unknown"
        assert action.reason == "create_outcome_unknown"
        assert action.confirmed_draft is None
        assert action.number is None
    else:
        assert action.status == "reconciled"
        assert action.confirmed_draft is True
        assert action.number == NUMBER


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_publication_cannot_follow_a_switch_from_simulation_to_github(
    stand: Stand,
) -> None:
    p, sim = stand.practice, stand.remote
    publisher = p.plan.publisher
    assert publisher is not None
    changed = replace(
        publisher, destination={**publisher.destination, "mode": "github"}
    )
    plan = replace(p.plan, publisher=changed)
    live = replace(p, team=replace(p.team, repair=plan))
    await stand.decide("approve")

    result = await live.settle()
    await p.settle()
    page = await stand.actions()

    assert result == "succeeded"
    assert not sim.reads
    assert not sim.writes
    assert not page.items[0].confirmed_draft


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize("app_target", [True])
async def test_app_approval_uses_scoped_grants_and_records_the_confirmed_link(
    stand: Stand,
    tmp_path: Path,
) -> None:
    p, host = stand.practice, stand.remote
    assert isinstance(host, AppHost)
    await stand.decide("approve")
    assert not host.calls

    await p.settle()
    published = await stand.actions()
    await p.settle()
    result = await p.settle()
    page = await stand.actions()
    transfer = await stand.pilot_number(tmp_path, page)

    assert result == "succeeded"
    assert transfer.returncode == 0, transfer.stderr
    assert transfer.stdout == f"{NUMBER}\n".encode()
    assert not transfer.stderr
    assert host.grants == [
        {"repository_ids": [LIVE.repository_id], "permissions": scope}
        for scope in (PUBLISH, CREATE)
    ]
    assert published.items[0].confirmed_draft is None
    assert published.items[0].url is None
    (draft,) = page.items
    assert draft.confirmed_draft
    assert draft.bound_commit_sha == stand.review.item.bound_commit_sha == host.head
    assert draft.number == NUMBER
    assert (
        draft.url == f"https://github.com/{LIVE.owner}/{LIVE.repository}/pull/{NUMBER}"
    )
    assert [path for path, _ in host.writes].count("/pulls") == 1
