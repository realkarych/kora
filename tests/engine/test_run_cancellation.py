import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import insert, select, update

from kora.api.installed_worker import installed_worker_profile
from kora.cel_eval.thread import Evaluator
from kora.db.claim_source_values import prepare_claim_sources
from kora.db.connection import Database, DatabaseSettings
from kora.db.reads import has_physical_attempt, namespace_outstanding_usage
from kora.db.tables import approval_request, attempt, event, node_instance, run, wait
from kora.db.team_admin_queries import lock_namespace, lock_team_identities
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.tokens import revoke_token
from kora.engine.agent_completion import close_cancelled_attempt
from kora.engine.claim_sources import update_claim_sources
from kora.engine.expiry import observe_attempt_expiry
from kora.engine.run_cancellation import RunCancellation, StaleCancellation
from kora.ir.json import JsonObjectField, parse_json_object
from kora.protocols.authentication import NamespaceGrant, Principal
from kora.protocols.identity import Handle
from tests.api.claim_support import admit_expiry_run
from tests.api.deployment_cases import NAMESPACE, evaluator, skeleton_ir
from tests.api.run_read_support import token
from tests.db.seed import Seeder
from tests.db.test_graph_credential_guard import postgres_pid, wait_for_blocked_writer
from tests.engine.claim_support import ClaimCase, claim_case
from tests.engine.graph_output_cases import child
from tests.engine.heartbeat_support import heartbeat, heartbeat_body
from tests.engine.subgraph_support import loop_case
from tests.engine.test_agent_completion import closed_grant
from tests.engine.test_attempt_heartbeats import sealed_request
from tests.engine.test_claim_sources import ALLOWANCE
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.team_authorization.test_team_browser import person
from tests.team_authorization.test_team_clients import grant

__all__ = ["evaluator"]


async def cancellation(database: Database, case: ClaimCase) -> RunCancellation:
    parent = case.binding.run
    key = await token(database, parent.namespace_id)
    user = Principal(
        kind="user",
        owner="saved-actor",
        token_id=key,
        runtime=None,
        namespaces=(
            NamespaceGrant(namespace_id=parent.namespace_id, transcripts=False),
        ),
        approve=False,
        platform=False,
    )
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    return RunCancellation(
        user, NAMESPACE, parent.run_id, case.clock.now, case.identifiers, profile.limits
    )


@pytest.mark.asyncio
async def test_cancel_undispatched_closes_waits_and_preserves_history(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    action = await cancellation(database, case)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        waiting = await seed.node(action.run_id, "review", "waiting")
        previous = await seed.node(action.run_id, "previous", "succeeded")
        await seed.attempt(previous, "succeeded")
        key = seed.new_id()
        await writer.execute(
            insert(wait).values(
                id=key,
                node_instance_id=waiting,
                kind="approval",
                status="open",
                **seed.stamps(),
            )
        )
        await writer.execute(
            insert(approval_request).values(
                id=seed.new_id(),
                wait_id=key,
                node_instance_id=waiting,
                channel="inbox",
                status="pending",
                form={},
                run_cost={},
                delivery={"revision": 1},
                **seed.stamps(),
            )
        )

    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        outstanding = await action.apply(writer, preview.revision, "superseded")
    async with database.read_transaction() as reader:
        states = {
            key: state
            for key, state in await reader.execute(
                select(node_instance.c.id, node_instance.c.status)
            )
        }
        remaining = await namespace_outstanding_usage(
            reader, case.binding.run.namespace_id
        )
        closed = await reader.scalar(select(wait.c.status))
        approval = (
            await reader.execute(
                select(approval_request.c.status, approval_request.c.delivery)
            )
        ).one()
        attempts = list(await reader.scalars(select(attempt.c.status)))

    assert preview.cancellable
    assert preview.nodes == 2
    assert preview.attempts == 1
    assert set(preview.node_ids) == {case.binding.node_id, waiting}
    assert preview.attempt_ids == (case.binding.attempt_id,)
    assert outstanding == remaining == 0
    assert states == {
        previous: "succeeded",
        waiting: "cancelled",
        case.binding.node_id: "cancelled",
    }
    assert sorted(attempts) == ["cancelled", "succeeded"]
    assert closed == "cancelled"
    assert tuple(approval) == ("cancelled", {"desired_state": "closed", "revision": 2})


@pytest.mark.asyncio
async def test_granted_cancel_persists_until_verified_closure(
    database_settings: DatabaseSettings, evaluator: Evaluator
) -> None:
    database = Database(database_settings)
    try:
        case = await claim_case(database, evaluator)
        await admit_expiry_run(database, case, "1h")
        action = await cancellation(database, case)
        grant = (await case.claim(database)).delivery
        assert grant is not None
        async with database.read_snapshot() as reader:
            preview = await action.preview(reader, 0, 50)

        async def apply() -> int:
            async with database.transaction() as writer:
                return await action.apply(writer, preview.revision, "stop")

        counts = await asyncio.gather(apply(), apply())
    finally:
        await database.close()
    reopened = Database(database_settings)
    try:
        async with reopened.read_transaction() as reader:
            saved = (
                await reader.execute(
                    select(
                        attempt.c.status,
                        attempt.c.desired_state,
                        attempt.c.cancel_cause,
                        attempt.c.recovery_required,
                    )
                )
            ).one()
            held = await has_physical_attempt(reader, action.run_id)
            charged = await namespace_outstanding_usage(
                reader, case.binding.run.namespace_id
            )
        async with closed_grant(
            reopened, case, grant.system, fault="not_started", seal=False
        ) as (authority, current):
            await close_cancelled_attempt(authority, current, personal_codex=True)
        async with reopened.transaction() as writer:
            repeated = await action.apply(writer, preview.revision, None)
        async with reopened.read_transaction() as reader:
            released = not await has_physical_attempt(reader, action.run_id)
            kinds = list(await reader.scalars(select(event.c.kind)))
    finally:
        await reopened.close()

    assert counts == [1, 1]
    assert tuple(saved) == ("claimed", "cancel", "cancel", True)
    assert held
    assert charged == 1
    assert repeated == 0
    assert released
    assert (
        kinds.count("run.cancellation_requested") == kinds.count("run.cancelled") == 1
    )
    assert kinds.count("attempt.cancelled") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["verified_history", "sealed", "new_grant"])
async def test_cancel_rechecks_grant_after_preview(
    database: Database, evaluator: Evaluator, change: str
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    action = await cancellation(database, case)
    first = (await case.claim(database)).delivery
    assert first is not None
    grant = first.system
    async with database.read_snapshot() as reader:
        before = await action.preview(reader, 0, 50)

    if change == "verified_history":
        ack = heartbeat_body(grant).model_copy(
            update={"grant_history_complete": grant.grant_history}
        )
        await heartbeat(database, case, AuthorityClock(case.clock.now()), ack)
    elif change == "sealed":
        prepared = prepare_claim_sources(
            {"execution_request": parse_json_object(sealed_request())},
            {"execution_request": ALLOWANCE},
        )
        async with database.transaction() as writer:
            context = await case.context(writer)
            await update_claim_sources(
                writer,
                context.locks,
                case.binding,
                prepared,
                action.limits.snapshot.sources,
                2,
                case.clock.now(),
            )
    else:
        case.clock.advance(121)
        query = case.query.model_copy(update={"claim_id": "next-claim"})
        second = (await replace(case, query=query).claim(database)).delivery
        assert second is not None
        assert second.system.lease_epoch == grant.lease_epoch + 1
    with pytest.raises(StaleCancellation):
        async with database.transaction() as writer:
            await action.apply(writer, before.revision, None)
    async with database.read_snapshot() as reader:
        after = await action.preview(reader, 0, 50)

    assert after.revision != before.revision
    assert after.cancellable
    assert after.status == "running"
    assert after.attempt_ids == before.attempt_ids == (grant.attempt_id,)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["target", "status", "deadline", "token", "session"])
async def test_cancel_rechecks_before_mutation(
    database: Database, evaluator: Evaluator, change: str
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    action = await cancellation(database, case)
    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        if change == "target":
            await writer.execute(update(run).values(target_key="new"))
        elif change == "status":
            await writer.execute(update(node_instance).values(status="running"))
        elif change == "deadline":
            case.clock.advance(3600)
        elif change == "token":
            await revoke_token(writer, action.principal.token_id)
        else:
            action = replace(action, session_active=lambda: False)
    failure = (
        TeamAuthorityInvalid if change in ("session", "token") else StaleCancellation
    )

    with pytest.raises(failure):
        async with database.transaction() as writer:
            await action.apply(writer, preview.revision, None)
    async with database.read_transaction() as reader:
        status = await reader.scalar(select(run.c.status))
        intent = await reader.scalar(select(attempt.c.desired_state))

    assert status == "running"
    assert intent == "run"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "outstanding"),
    [
        ("", 0),
        ("unverified", 1),
        ("open_dispatcher", 1),
        ("no_shutdown", 1),
        ("lease", 1),
    ],
)
async def test_cancel_after_worker_heartbeat_before_publication(
    database: Database, evaluator: Evaluator, fault: str, outstanding: int
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    action = replace(await cancellation(database, case), personal_codex=True)
    grant = (await case.claim(database)).delivery
    assert grant is not None
    async with closed_grant(database, case, grant.system, fault=fault):
        pass
    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)

    async with database.transaction() as writer:
        remaining = await action.apply(writer, preview.revision, None)
    async with database.read_transaction() as reader:
        held = await has_physical_attempt(reader, action.run_id)
        events = list(await reader.scalars(select(event.c.kind)))
        outcome = await reader.scalar(select(attempt.c.outcome))

    assert remaining == outstanding
    assert held == bool(outstanding)
    assert events.count("attempt.cancelled") == 1 - outstanding
    assert outcome is None


@pytest.mark.asyncio
async def test_stale_team_principal_cannot_cancel_after_operator_revocation(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    directory = TeamDirectory()
    owner = await person(database, directory)
    namespace = case.binding.run.namespace_id
    await grant(database, directory, owner, namespace)
    action = replace(
        await cancellation(database, case),
        principal=Principal(
            kind="user",
            owner=owner,
            token_id=case.identifiers.new(),
            namespaces=(),
            team_grants=(membership(namespace, viewer=True, operator=True),),
            approve=False,
            runtime=None,
            platform=False,
        ),
        session_active=lambda: True,
        browser_identity=True,
    )
    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)
    waiter: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()

    async def cancel() -> bool:
        try:
            async with database.transaction() as writer:
                waiter.set_result(await postgres_pid(writer, database.dialect))
                await action.apply(writer, preview.revision, None)
        except TeamAuthorityInvalid:
            return False
        return True

    async with asyncio.TaskGroup() as tasks:
        async with database.transaction() as admin:
            blocker = await postgres_pid(admin, database.dialect)
            await lock_namespace(admin, namespace)
            task = tasks.create_task(cancel())
            await wait_for_blocked_writer(database, blocker, waiter)
            await lock_team_identities(admin, (owner,))
            await admin.execute(update(directory.membership).values(operator=False))
    async with database.read_transaction() as reader:
        status = await reader.scalar(select(run.c.status))
        intent = await reader.scalar(select(attempt.c.desired_state))

    assert status == "running"
    assert intent == "run"
    assert not task.result()


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", [True, False])
@pytest.mark.parametrize("cancel_first", [True, False])
async def test_no_runner_evidence_cannot_discard_saved_handle(
    database: Database, evaluator: Evaluator, sealed: bool, cancel_first: bool
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    action = await cancellation(database, case)
    decision = await case.claim(database)
    assert decision.delivery is not None
    grant = decision.delivery.system
    handle = Handle(
        runtime="local",
        attempt_id=grant.attempt_id,
        execution_domain_id=grant.execution_domain_id,
        host_hint=None,
        data=JsonObjectField({}),
    )
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt).values(handle=handle.model_dump(mode="json"))
        )

    async def apply() -> int:
        async with database.read_snapshot() as reader:
            page = await action.preview(reader, 0, 50)
        async with database.transaction() as writer:
            return await action.apply(writer, page.revision, None)

    if cancel_first:
        await apply()
    async with closed_grant(
        database, case, grant, fault="not_started", seal=sealed
    ) as (authority, current):
        if cancel_first:
            await close_cancelled_attempt(authority, current, personal_codex=True)
    remaining = await apply()
    async with database.read_transaction() as reader:
        held = await has_physical_attempt(reader, action.run_id)
        recovery = await reader.scalar(select(attempt.c.recovery_required))

    assert remaining == 1
    assert held
    assert recovery


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before_apply", "before_commit", "tick_first"])
async def test_attempt_expiry_precedes_cancel_through_commit(
    database: Database, evaluator: Evaluator, timing: str
) -> None:
    ir = skeleton_ir()
    child(ir, "graph", "nodes", "agent")["limits"] = {"timeout": "1s"}
    case = await claim_case(database, evaluator, ir)
    await admit_expiry_run(database, case, "1h")
    action = await cancellation(database, case)
    decision = await case.claim(database)
    assert decision.delivery is not None
    granted = decision.delivery.system
    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)

    async def apply() -> None:
        async with database.transaction() as writer:
            await action.apply(writer, preview.revision, None)
            if timing == "before_commit":
                case.clock.advance(1)

    if timing != "before_commit":
        case.clock.advance(1)
    if timing == "tick_first":
        async with database.transaction() as writer:
            await observe_attempt_expiry(await case.context(writer), granted.attempt_id)
    with pytest.raises(StaleCancellation):
        await apply()
    async with database.read_snapshot() as reader:
        after = await action.preview(reader, 0, 50)
        events = list(await reader.scalars(select(event.c.kind)))
    if timing != "tick_first":
        async with database.transaction() as writer:
            await observe_attempt_expiry(await case.context(writer), granted.attempt_id)
    async with database.read_snapshot() as reader:
        fresh = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        held = await action.apply(writer, fresh.revision, None)
    async with closed_grant(database, case, granted, ordinary=True) as (
        authority,
        current,
    ):
        await close_cancelled_attempt(authority, current, personal_codex=False)
    async with database.read_transaction() as reader:
        row = (
            await reader.execute(
                select(
                    attempt.c.status,
                    attempt.c.cancel_cause,
                    attempt.c.deadline_expired_at,
                )
            )
        ).one()
        remaining = await has_physical_attempt(reader, action.run_id)

    assert after.cancellable == (timing == "tick_first")
    assert "run.cancellation_requested" not in events
    assert fresh.cancellable
    assert held == 1
    assert tuple(row) == ("cancelled", "timeout", case.clock.now())
    assert not remaining


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched", [True, False])
async def test_wrapper_deadline_precedes_cancel_without_scheduler_tick(
    database: Database, dispatched: bool
) -> None:
    loop = await loop_case(database, timeout="1s")
    await loop.step()
    await loop.step()
    case = await loop.queued("loop@1.seed")
    if dispatched:
        await case.claim(database)
    action = replace(await cancellation(database, case), namespace="default")
    async with database.read_snapshot() as reader:
        page = await action.preview(reader, 0, 50)

    case.clock.advance(1)
    with pytest.raises(StaleCancellation):
        async with database.transaction() as writer:
            await action.apply(writer, page.revision, None)
    async with database.read_snapshot() as reader:
        after = await action.preview(reader, 0, 50)

    assert page.cancellable
    assert not after.cancellable
    assert after.status == "running"
