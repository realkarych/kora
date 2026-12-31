import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Literal

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, select, update

from kora.api.action_status import publication_item
from kora.cli.action_status import format_actions
from kora.db.action_status import read_actions, read_publications
from kora.db.connection import Database
from kora.db.tables import (
    approval_request,
    artifact_version,
    event,
    node_instance,
    run,
    run_account,
    team_identity,
    team_membership,
    wait,
)
from kora.engine import custom_publishers
from kora.engine.bound_approval import (
    BoundApprovalConflict,
    BoundApprovalSpec,
    read_bound_approval,
    resolve_bound_approval,
)
from kora.engine.custom_publishers import (
    Operation,
    PublicationPlan,
    PublicationProgress,
    PublicationState,
    advance_publication,
    publication_state,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.locks import TransitionLocks
from kora.engine.publication_authority import (
    code_review_form,
    preflight,
    review_question,
)
from kora.ir.json import JsonObjectField
from kora.ir.vcs_ref import VcsRef
from kora.models.action_status import ExternalActionPage, PublicationAction
from kora.plugins.publisher.offline import (
    Simulation,
)
from kora.protocols.authentication import Principal
from kora.protocols.inbox import BoundInboxAnswer, InboxItem
from kora.protocols.publisher import (
    ConfluenceTarget,
    Destination,
    Grant,
    PublicationIntent,
    Publisher,
    PublisherCatalog,
    PublisherRefused,
    PublisherReply,
    RepositoryTarget,
    TelegramTarget,
)
from tests.db.seed import DIGEST as DEPLOYMENT_DIGEST
from tests.db.seed import START, Seeder
from tests.engine.promotion_support import READ_LIMITS
from tests.engine.test_bound_approval import (
    BoundCase,
    open_case_approval,
    seed_bound_case,
)

BASE = "a" * 40
HEAD = "b" * 40
CONTENT = b"private-prompt"
DIGEST = sha256(CONTENT).hexdigest()
CHECKS = {"schema": "c" * 64, "source": "d" * 64}
CODE_CHECKS = {"verification": sha256(b"passed").hexdigest()}


def repository(kind: Literal["github", "gitlab"]) -> RepositoryTarget:
    return RepositoryTarget(
        name=f"{kind}:drafts",
        kind=kind,
        repo="team/widgets",
        base_branch="main",
        repository_id="123",
        account_id="456",
    )


GITHUB = repository("github")
GITLAB = repository("gitlab")
PAGE = ConfluenceTarget(
    name="confluence:reports", site="team", space="OPS", parent_page="123"
)
MESSAGE = TelegramTarget(
    name="telegram:reports",
    chat_id="-124",
    max_bytes=64,
    informational_no_approval=True,
    require_approval=False,
)
APPROVED_MESSAGE = TelegramTarget(
    name="telegram:restricted", chat_id="-123", max_bytes=64
)


Effect = Callable[[Publisher, Operation], Awaitable[PublisherReply]]


@dataclass
class RemoteCall:
    adapter: Publisher
    effect: Effect

    async def lookup_readonly(self) -> PublisherReply:
        return await self.effect(self.adapter, "lookup")


class RemoteVcs(RemoteCall):
    async def publish_ref(self) -> PublisherReply:
        return await self.effect(self.adapter, "publish")

    async def create_request(self) -> PublisherReply:
        return await self.effect(self.adapter, "create")


class RemoteService(RemoteCall):
    async def publish_once(self) -> PublisherReply:
        return await self.effect(self.adapter, "create")


@dataclass
class Stand:
    case: BoundCase
    database: Database
    remote: Simulation
    intent: PublicationIntent
    catalog: PublisherCatalog

    def with_effect(self, effect: Effect) -> None:
        binding = self.remote.binding()

        def prepare(intent: PublicationIntent, payload: bytes) -> Publisher:
            adapter = self.remote.prepare(intent, payload)
            if isinstance(intent.target, RepositoryTarget):
                return RemoteVcs(adapter, effect)
            return RemoteService(adapter, effect)

        provider = replace(binding.provider, implementation=prepare)
        self.catalog = replace(
            self.catalog, bindings=(replace(binding, provider=provider),)
        )

    async def advance(self) -> bool | None:
        return await advance_publication(
            self.database,
            self.catalog,
            self.intent,
            CONTENT,
            self.case.clock.now,
            asyncio.get_running_loop().time() + 10,
            lambda: False,
        )

    async def advance_plan(self, payload: bytes = CONTENT) -> PublicationProgress:
        async def checked(run_id: str, node_id: str) -> tuple[PublicationIntent, bytes]:
            assert (run_id, node_id) == (self.case.run_id, self.case.node_id)
            return self.intent, payload

        plan = PublicationPlan(
            self.intent.grant, DEPLOYMENT_DIGEST, self.catalog, checked
        )
        return await plan.advance(
            self.database,
            self.case.run_id,
            self.case.clock.now,
            asyncio.get_running_loop().time() + 10,
            lambda: False,
        )

    async def state(self) -> PublicationState:
        async with self.database.read_transaction() as reader:
            result = await publication_state(reader, self.case.node_id)
        assert result is not None
        return result

    def writes(self) -> tuple[int, int, int, int]:
        host = self.remote
        return (
            len(host.branches),
            len(host.requests),
            len(host.pages),
            len(host.messages),
        )


async def code_review(
    database: Database, case: BoundCase, target: RepositoryTarget, reviewer: str
) -> tuple[str, str]:
    ref = VcsRef.model_validate(
        {
            "repo": target.repo,
            "branch": f"kora/review/{case.run_id}",
            "commit": HEAD,
            "base_commit": BASE,
            "changed_paths": ["src/input.py"],
            "diff_stat": "1 file changed",
            "pushed_by": {
                "kind": "local_service",
                "provider_instance": "offline",
                "stable_id": "candidate",
                "display_name": "Candidate",
            },
        }
    )
    opened = await open_case_approval(
        database,
        case,
        BoundApprovalSpec(
            node_id=case.node_id,
            node_path=case.node_path,
            context_artifact_version_id=case.artifact_id,
            bound_commit_sha=HEAD,
            target_ref=ref,
            wake_at=case.wake_at,
            gate_digests={**CODE_CHECKS, "publication.artifact": DIGEST},
            form=JsonObjectField(code_review_form(target, CONTENT.decode(), "passed")),
        ),
    )
    principal = Principal(
        kind="user",
        owner=reviewer,
        token_id=case.identifiers.new(),
        namespaces=(),
        approve=True,
        platform=False,
        runtime=None,
    )
    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_run(case.run_id)
        record = await read_bound_approval(
            writer, case.scope.namespace_id, opened.approval_id
        )
        assert record is not None
        answer = BoundInboxAnswer(revision=record.revision, decision="approve")
        await resolve_bound_approval(
            ExpiryContext(
                writer,
                locks,
                case.scope,
                case.run_id,
                case.clock.now,
                case.identifiers,
                READ_LIMITS,
                1_000_000,
            ),
            opened.approval_id,
            reply=(principal, answer, lambda: True),
            observed_head_sha=HEAD,
            expected_target_ref=ref,
        )
    return opened.approval_id, record.revision


async def artifact_review(
    database: Database, case: BoundCase, target: Destination, reviewer: str
) -> tuple[str, str]:
    item = InboxItem(
        version=1,
        id=case.node_id,
        step=case.node_path,
        graph="reports",
        run_id="run_" + case.run_id,
        graph_version_id="gv_" + case.scope.version_id,
        question=review_question(target),
        deadline=case.wake_at,
        agent="write",
        attempt_id=case.identifiers.new(),
        result_id=case.artifact_id,
        session_id=case.identifiers.new(),
        result_digest=DIGEST,
        session_digest="e" * 64,
        schema_digest=CHECKS["schema"],
        source_digest=CHECKS["source"],
        graph_digest="f" * 64,
        cost_digest="0" * 64,
    )
    timer = case.identifiers.new()
    async with database.transaction() as writer:
        await writer.execute(
            insert(wait).values(
                id=timer,
                node_instance_id=item.id,
                kind="approval",
                status="resolved",
                wake_at=item.deadline,
                created_at=START,
                updated_at=START,
            )
        )
        await writer.execute(
            insert(approval_request).values(
                id=item.id,
                node_instance_id=item.id,
                channel="inbox",
                wait_id=timer,
                form=item.model_dump(mode="json"),
                status="approved",
                run_cost={},
                context_artifact_version_id=item.result_id,
                bound_digests={"review": item.revision()},
                response={
                    "version": 1,
                    "decision": "approve",
                    "revision": item.revision(),
                },
                approver={"kind": "user", "owner": reviewer},
                created_at=START,
                updated_at=START,
            )
        )
    return item.id, item.revision()


async def setup(database: Database, target: Destination) -> Stand:
    vcs = isinstance(target, RepositoryTarget)
    case = await seed_bound_case(database, "pending" if vcs else "succeeded")
    scope = case.scope
    reviewer = case.identifiers.new()
    async with database.transaction() as writer:
        seed = Seeder(writer, case.clock, case.identifiers)
        revision = await GraphAccounts().set_enabled(
            writer, scope.namespace_id, scope.graph_id, True, START
        )
        await writer.execute(
            insert(run_account).values(
                run_id=case.run_id,
                graph_id=scope.graph_id,
                revision=revision,
                **seed.stamps(),
            )
        )
        await writer.execute(
            insert(team_identity).values(
                id=reviewer,
                issuer="https://team.example",
                subject="reviewer",
                enabled=True,
                **seed.stamps(),
            )
        )
        await writer.execute(
            insert(team_membership).values(
                owner_id=reviewer,
                namespace_id=scope.namespace_id,
                viewer=True,
                transcripts=True,
                approve=True,
                operator=False,
                editor=False,
                admin=False,
                **seed.stamps(),
            )
        )
        await seed.events(scope.namespace_id, case.run_id, 1, "run.created")
        await writer.execute(
            update(event).values(
                actor={"kind": "user", "owner": case.identifiers.new()}
            )
        )
        await writer.execute(
            update(node_instance).values(
                kind="human_input" if target.require_approval else "agent"
            )
        )
        await writer.execute(
            update(artifact_version).values(
                output_name="patch" if vcs else "summary",
                type_name="VcsRef" if vcs else "StructuredOutput",
                digest=DIGEST,
                payload_digest=DIGEST,
                size=len(CONTENT),
                contract_digest=CHECKS["schema"],
                validation_result={
                    "outcome": "valid",
                    "source_binding_digest": CHECKS["source"],
                },
            )
        )
    key = revision_digest = None
    if isinstance(target, RepositoryTarget):
        key, revision_digest = await code_review(database, case, target, reviewer)
    elif target.require_approval:
        key, revision_digest = await artifact_review(database, case, target, reviewer)
    grant = Grant(
        namespace_id=scope.namespace_id,
        graph_id=scope.graph_id,
        graph_version_id=scope.version_id,
        step=case.node_path,
        destination=target.name,
    )
    intent = PublicationIntent(
        grant=grant,
        target=target,
        run_id=case.run_id,
        node_id=case.node_id,
        approval_id=key,
        approval_revision=revision_digest,
        artifact_id=case.artifact_id,
        artifact_digest=DIGEST,
        checks=CODE_CHECKS if vcs else CHECKS,
        commit=HEAD if vcs else None,
        base_commit=BASE if vcs else None,
    )
    host = Simulation(target, BASE, {HEAD: (BASE, DIGEST)})
    return Stand(
        case,
        database,
        host,
        intent,
        PublisherCatalog((host.binding(),), (grant,)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [GITHUB, GITLAB, PAGE, MESSAGE, APPROVED_MESSAGE])
async def test_one_checked_publication(
    database: Database, target: Destination, caplog: pytest.LogCaptureFixture
) -> None:
    stand = await setup(database, target)
    async with database.read_transaction() as reader:
        accepted = await preflight(reader, stand.catalog, stand.intent.grant)

    for _ in range(3):
        await stand.advance()
    state = await stand.state()
    async with database.read_transaction() as reader:
        args = (reader, stand.case.scope.namespace_id, stand.case.run_id, None, 10)
        (row,) = await read_publications(*args)
        drafts = await read_actions(*args)
    receipt = publication_item(row, args[1], args[2])
    page = ExternalActionPage(
        run_id="run_" + args[2], items=(receipt,), observed_at=START, next_cursor=None
    )

    assert accepted == target
    assert state.stage == "closed"
    assert state.reply.status == "created"
    assert receipt.status == "created"
    assert receipt.approval_id == stand.intent.approval_id
    assert receipt.intent_digest == stand.intent.digest()
    assert target.name in format_actions(page)
    assert not drafts
    assert (
        "private-prompt" not in page.model_dump_json() + row.observation + caplog.text
    )
    if isinstance(target, RepositoryTarget):
        assert stand.writes() == (1, 1, 0, 0)
        assert stand.remote.branches == {stand.intent.branch: HEAD}
        assert stand.remote.requests[0].draft
    elif isinstance(target, ConfluenceTarget):
        assert stand.writes() == (0, 0, 1, 0)
        assert stand.remote.pages[0].marker == stand.intent.digest()
    else:
        assert isinstance(target, TelegramTarget)
        assert stand.writes() == (0, 0, 0, 1)
        assert stand.remote.messages == [(target.chat_id, CONTENT)]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [GITHUB, GITLAB, PAGE, MESSAGE])
@pytest.mark.parametrize("fault", ["timeout", "crash"])
async def test_recover_without_repeating_a_write(
    database: Database, target: Destination, fault: str
) -> None:
    stand = await setup(database, target)
    if isinstance(target, RepositoryTarget):
        await stand.advance()
    original = custom_publishers.invoke
    calls: list[str] = []

    async def interrupted(publisher: Publisher, operation: Operation) -> PublisherReply:
        calls.append(operation)
        result = await original(publisher, operation)
        if operation == "create":
            if fault == "timeout":
                raise TimeoutError
            raise asyncio.CancelledError
        return result

    stand.with_effect(interrupted)

    if fault == "timeout":
        assert await stand.advance() is False
    else:
        with pytest.raises(asyncio.CancelledError):
            await stand.advance()
    before = await stand.state()
    writes = stand.writes()
    stand.case.clock.advance(59)
    assert await stand.advance() is False
    stand.case.clock.advance(1)
    restarted = replace(stand, catalog=replace(stand.catalog))
    await restarted.advance()
    assert await restarted.advance() is None
    after = await restarted.state()

    assert before.stage == "creating"
    assert before.reply.status == "unknown"
    assert after.stage == "closed"
    assert writes == stand.writes()
    if target == MESSAGE:
        assert calls == ["create"]
        assert after.reply.status == "unknown"
    else:
        assert calls == ["create", "lookup"]
        assert after.reply.status == "observed"


async def ready_to_create(
    database: Database, target: Destination, change: str
) -> Stand:
    stand = await setup(database, target)
    async with database.transaction() as writer:
        await writer.execute(update(run).values(needs_scheduling=True))
    if change == "expired":
        stand.case.clock.advance(3590)
    if isinstance(target, RepositoryTarget):
        await stand.advance_plan()
    return stand


async def stop_writes(stand: Stand, change: str) -> None:
    case = stand.case
    case.clock.advance(60)
    if change == "expired":
        return
    async with stand.database.transaction() as writer:
        if change == "reviewer":
            await writer.execute(update(team_membership).values(approve=False))
        elif change == "account":
            await GraphAccounts().set_enabled(
                writer,
                case.scope.namespace_id,
                case.scope.graph_id,
                False,
                case.clock.now(),
            )
        else:
            await writer.execute(
                update(run).values(
                    status=change, finished_at=case.clock.now(), needs_scheduling=False
                )
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [GITLAB, PAGE])
@pytest.mark.parametrize(
    "change", ["expired", "reviewer", "account", "cancelled", "failed"]
)
async def test_plan_reconciles_lost_create_after_write_authority_ends(
    database: Database, target: Destination, change: str
) -> None:
    stand = await ready_to_create(database, target, change)
    case = stand.case
    calls: list[Operation] = []

    async def lost(publisher: Publisher, operation: Operation) -> PublisherReply:
        calls.append(operation)
        reply = await custom_publishers.invoke(publisher, operation)
        if operation == "create":
            raise TimeoutError
        return reply

    stand.with_effect(lost)
    await stand.advance_plan()
    before = await stand.state()
    writes = stand.writes()
    await stop_writes(stand, change)

    recovered = await stand.advance_plan()
    repeated = await stand.advance_plan()
    after = await stand.state()
    async with database.read_transaction() as reader:
        (row,) = await read_publications(
            reader, case.scope.namespace_id, case.run_id, None, 10
        )
    receipt = publication_item(row, case.scope.namespace_id, case.run_id)

    assert before.stage == "creating"
    assert recovered is True
    assert repeated is None
    assert after.stage == "closed"
    assert after.reply.status == "observed"
    assert receipt.status == "reconciled"
    assert calls == ["create", "lookup"]
    assert stand.writes() == writes


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [GITLAB, PAGE])
@pytest.mark.parametrize(
    "change", ["expired", "reviewer", "account", "cancelled", "failed"]
)
async def test_plan_blocks_new_create_after_write_authority_ends(
    database: Database, target: Destination, change: str
) -> None:
    stand = await ready_to_create(database, target, change)
    await stop_writes(stand, change)

    if change in ("cancelled", "failed"):
        assert await stand.advance_plan() is None
    else:
        with pytest.raises(PublisherRefused):
            await stand.advance_plan()
    async with database.read_transaction() as reader:
        state = await publication_state(reader, stand.case.node_id)

    if isinstance(target, RepositoryTarget):
        assert state is not None
        assert state.stage == "published"
        assert stand.writes() == (1, 0, 0, 0)
    else:
        assert state is None
        assert stand.writes() == (0, 0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["publishing", "lookup"])
async def test_cancelled_run_finishes_pending_reservation(
    database: Database, stage: str
) -> None:
    stand = await setup(database, GITLAB if stage == "publishing" else PAGE)
    calls: list[Operation] = []

    async def lost(publisher: Publisher, operation: Operation) -> PublisherReply:
        calls.append(operation)
        reply = await custom_publishers.invoke(publisher, operation)
        if operation == "publish":
            raise TimeoutError
        if operation == "create":
            raise OSError
        return reply

    stand.with_effect(lost)
    await stand.advance()
    before = await stand.state()
    await stop_writes(stand, "cancelled")

    recovered = await stand.advance_plan()
    after = await stand.state()

    assert before.stage == stage
    assert recovered is True
    assert after.stage == "closed"
    if stage == "publishing":
        assert after.reply.status == "unknown"
        assert calls == ["publish"]
    else:
        assert after.reply.status == "observed"
        assert calls == ["create", "lookup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["payload", "intent"])
async def test_lookup_rejects_substituted_result(
    database: Database, change: str
) -> None:
    stand = await setup(database, PAGE)

    async def lost(publisher: Publisher, operation: Operation) -> PublisherReply:
        await custom_publishers.invoke(publisher, operation)
        raise TimeoutError

    stand.with_effect(lost)
    await stand.advance()
    before = await stand.state()
    await stop_writes(stand, "cancelled")
    if change == "intent":
        stand.intent = stand.intent.model_copy(
            update={"artifact_id": stand.case.identifiers.new()}
        )
    payload = b"changed" if change == "payload" else CONTENT

    with pytest.raises(PublisherRefused):
        await stand.advance_plan(payload)
    after = await stand.state()

    assert before.stage == "creating"
    assert after == before
    assert len(stand.remote.pages) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["closed", "head", "ready", "two", "pagination", "unreadable", "pages"]
)
async def test_uncertain_history_is_unknown(database: Database, fault: str) -> None:
    stand = await setup(database, PAGE if fault == "pages" else GITLAB)
    host = stand.remote
    if fault != "pages":
        await stand.advance()
    original = custom_publishers.invoke

    async def lost(publisher: Publisher, operation: Operation) -> PublisherReply:
        reply = await original(publisher, operation)
        if operation == "create":
            raise OSError("private-prompt")
        return reply

    stand.with_effect(lost)
    await stand.advance()
    if fault == "pages":
        host.pages.append(host.pages[0])
    elif fault == "pagination":
        host.paginated = True
    elif fault == "unreadable":
        host.readable = False
    elif fault == "two":
        host.requests.append(host.requests[0])
    elif fault == "closed":
        host.requests[0] = replace(host.requests[0], open=False)
    elif fault == "head":
        host.requests[0] = replace(host.requests[0], head_sha=BASE)
    else:
        host.requests[0] = replace(host.requests[0], draft=False)
    before = stand.writes()

    await stand.advance()
    await stand.advance()
    state = await stand.state()

    assert state.stage == "closed"
    assert state.reply.status == "unknown"
    assert state.reply.number is None
    assert "private-prompt" not in state.model_dump_json()
    assert stand.writes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "commit",
        "digest",
        "checks",
        "revision",
        "destination",
        "artifact",
        "reviewer",
        "account",
        "cancel",
        "self",
        "run",
        "expired",
        "approval",
    ],
)
async def test_recheck_approved_code_before_effect(
    database: Database, change: str
) -> None:
    stand = await setup(database, GITLAB)
    intent = stand.intent
    if change == "commit":
        stand.intent = intent.model_copy(update={"commit": "f" * 40})
    elif change == "digest":
        stand.intent = intent.model_copy(update={"artifact_digest": "1" * 64})
    elif change == "checks":
        stand.intent = intent.model_copy(update={"checks": {"other": "2" * 64}})
    elif change == "revision":
        stand.intent = intent.model_copy(update={"approval_revision": "3" * 64})
    elif change == "run":
        stand.intent = intent.model_copy(
            update={"run_id": stand.case.identifiers.new()}
        )
    elif change == "destination":
        other = GITLAB.model_copy(update={"base_branch": "release"})
        stand.intent = intent.model_copy(update={"target": other})
        stand.remote.target = other
        stand.catalog = replace(stand.catalog, bindings=(stand.remote.binding(),))
    elif change == "expired":
        stand.case.clock.advance(3600)
    else:
        async with database.transaction() as writer:
            if change == "reviewer":
                await writer.execute(update(team_membership).values(transcripts=False))
            elif change == "cancel":
                await writer.execute(update(run).values(status="cancelled"))
            elif change == "artifact":
                await writer.execute(update(artifact_version).values(digest="9" * 64))
            elif change == "approval":
                await writer.execute(update(approval_request).values(status="rejected"))
            elif change == "self":
                await writer.execute(
                    update(event)
                    .where(event.c.kind == "run.created")
                    .values(
                        actor={
                            "kind": "user",
                            "owner": await writer.scalar(select(team_identity.c.id)),
                        }
                    )
                )
            else:
                await GraphAccounts().set_enabled(
                    writer,
                    intent.grant.namespace_id,
                    intent.grant.graph_id,
                    False,
                    START,
                )

    with pytest.raises(PublisherRefused):
        await stand.advance()

    assert stand.writes() == (0, 0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["check", "target", "revoke", "decision"])
async def test_service_approval_cannot_be_reused(
    database: Database, change: str
) -> None:
    stand = await setup(database, PAGE)
    if change == "target":
        other = PAGE.model_copy(update={"parent_page": "56"})
        stand.intent = stand.intent.model_copy(update={"target": other})
        stand.remote.target = other
        stand.catalog = replace(stand.catalog, bindings=(stand.remote.binding(),))
    elif change == "check":
        stand.intent = stand.intent.model_copy(
            update={"checks": {**CHECKS, "other": "e" * 64}}
        )
    else:
        async with database.transaction() as writer:
            if change == "revoke":
                await writer.execute(update(team_membership).values(approve=False))
            else:
                await writer.execute(
                    update(approval_request).values(response={"decision": "approve"})
                )

    with pytest.raises(PublisherRefused):
        await stand.advance()

    assert not stand.remote.pages


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "revoke", "existing", "digest"])
async def test_each_vcs_phase_has_one_chance(database: Database, fault: str) -> None:
    stand = await setup(database, GITLAB)
    original = custom_publishers.invoke
    calls: list[str] = []

    async def counted(publisher: Publisher, operation: Operation) -> PublisherReply:
        calls.append(operation)
        reply = await original(publisher, operation)
        if fault == "timeout":
            raise TimeoutError
        if fault == "digest":
            return reply.model_copy(update={"intent_digest": "0" * 64})
        return reply

    stand.with_effect(counted)
    if fault == "existing":
        stand.remote.branches[stand.intent.branch] = BASE

    await stand.advance()
    stand.case.clock.advance(60)
    if fault == "revoke":
        async with database.transaction() as writer:
            await writer.execute(update(team_membership).values(viewer=False))
        with pytest.raises(PublisherRefused):
            await stand.advance()
    else:
        await stand.advance()
        await stand.advance()
    state = await stand.state()

    assert calls == ["publish"]
    assert not stand.remote.requests
    assert stand.remote.branches[stand.intent.branch] == (
        BASE if fault == "existing" else HEAD
    )
    assert (
        state.reply.status
        == {
            "timeout": "unknown",
            "existing": "refused",
            "revoke": "published",
            "digest": "unknown",
        }[fault]
    )


@pytest.mark.asyncio
async def test_reservation_survives_cancellation_and_concurrent_restart(
    database: Database,
) -> None:
    stand = await setup(database, MESSAGE)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def paused(publisher: Publisher, operation: Operation) -> PublisherReply:
        entered.set()
        await release.wait()
        raise AssertionError

    stand.with_effect(paused)

    task = asyncio.create_task(stand.advance())
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            during = await stand.state()
            contender = await stand.advance()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    stand.case.clock.advance(60)
    await stand.advance()
    after = await stand.state()

    assert during.stage == "creating"
    assert contender is False
    assert after.stage == "closed"
    assert after.reply.status == "unknown"
    assert not stand.remote.messages
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_preflight_needs_plugin_scope_and_account(database: Database) -> None:
    stand = await setup(database, MESSAGE)
    grant = stand.intent.grant
    missing = replace(stand.catalog, bindings=())
    denied = replace(stand.catalog, grants=())

    async with database.read_transaction() as reader:
        for catalog in (missing, denied):
            with pytest.raises(PublisherRefused):
                await preflight(reader, catalog, grant)
    async with database.transaction() as writer:
        await GraphAccounts().set_enabled(
            writer, grant.namespace_id, grant.graph_id, False, START
        )
    async with database.read_transaction() as reader:
        with pytest.raises(PublisherRefused):
            await preflight(reader, stand.catalog, grant)

    assert not stand.remote.messages


@pytest.mark.asyncio
async def test_informational_bytes_are_limited_before_dispatch(
    database: Database,
) -> None:
    stand = await setup(database, MESSAGE.model_copy(update={"max_bytes": 1}))

    with pytest.raises(PublisherRefused):
        await stand.advance()

    assert not stand.remote.messages


@pytest.mark.parametrize("target", [GITHUB, GITLAB, PAGE])
def test_code_and_documents_always_require_approval(target: Destination) -> None:
    config = target.model_dump()

    with pytest.raises(ValidationError):
        type(target).model_validate(
            {
                **config,
                "require_approval": False,
                "informational_no_approval": True,
            }
        )

    assert target.require_approval


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://evil.example/acme/repo/pull/1",
        "https://gitlab.com/team/widgets/-/merge_requests/1?next=evil",
        "https://gitlab.com/team/../-/merge_requests/1",
        "https://gitlab.com/team/widgets/-/merge_requests/2",
    ],
)
def test_receipt_rejects_arbitrary_links(url: str) -> None:
    key = "0" * 26

    with pytest.raises(ValidationError):
        PublicationAction(
            approval_id=key,
            node_instance_id="node_" + key,
            step="review",
            action_kind="gitlab",
            destination=GITLAB.name,
            status="created",
            bound_commit_sha=HEAD,
            observed_head_sha=HEAD,
            confirmed_draft=True,
            external_id="123",
            number=1,
            url=url,
            artifact_digest=DIGEST,
            intent_digest=DIGEST,
            observed_at=START,
        )


@pytest.mark.asyncio
async def test_stopped_before_commit_rolls_back_the_reservation(
    database: Database,
) -> None:
    stand = await setup(database, PAGE)
    checked = False

    def stopped() -> bool:
        nonlocal checked
        was_checked = checked
        checked = True
        return was_checked

    with pytest.raises(BoundApprovalConflict):
        await advance_publication(
            database,
            stand.catalog,
            stand.intent,
            CONTENT,
            stand.case.clock.now,
            asyncio.get_running_loop().time() + 10,
            stopped,
        )
    async with database.read_transaction() as reader:
        state = await publication_state(reader, stand.intent.node_id)

    assert state is None
    assert not stand.remote.pages
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [GITHUB, GITLAB, PAGE, APPROVED_MESSAGE])
async def test_unbound_intent_is_invalid(
    database: Database, target: Destination
) -> None:
    stand = await setup(database, target)
    raw = stand.intent.model_dump()

    with pytest.raises(ValidationError):
        PublicationIntent.model_validate(
            {
                **raw,
                "approval_id": None,
                "approval_revision": None,
            }
        )

    assert stand.writes() == (0, 0, 0, 0)


@pytest.mark.asyncio
async def test_ambiguous_create_link_cannot_escape_into_actions(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    stand = await setup(database, PAGE)

    async def redirect(publisher: Publisher, operation: Operation) -> PublisherReply:
        result = await custom_publishers.invoke(publisher, operation)
        return result.model_copy(update={"url": "javascript:private-prompt"})

    stand.with_effect(redirect)

    await stand.advance()
    await stand.advance()
    state = await stand.state()

    assert state.stage == "closed"
    assert state.reply.status == "unknown"
    assert state.reply.url is None
    assert "private-prompt" not in state.model_dump_json() + caplog.text
    assert len(stand.remote.pages) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"require_approval": False},
        {"informational_no_approval": True},
        {"max_bytes": 0},
        {"max_bytes": 4097},
        {"chat_id": "https://example.org/redirect"},
        {"token": "private-prompt"},
    ],
)
def test_telegram_requires_a_strict_installation_binding(
    changes: dict[str, object],
) -> None:
    config = APPROVED_MESSAGE.model_dump()

    with pytest.raises(ValidationError) as rejected:
        TelegramTarget.model_validate({**config, **changes})

    assert "private-prompt" not in str(rejected.value)
