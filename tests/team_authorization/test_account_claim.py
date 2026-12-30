import asyncio
import json
from dataclasses import replace

import pytest
from sqlalchemy import event, insert

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.engine.attempt_claims import (
    ClaimOutcome,
    claim_attempt,
)
from kora.engine.cancellation import CancellationOutcome
from kora.engine.claim_context import ClaimAccessRejected
from kora.engine.claim_selection import prepare_selected_claim
from kora.engine.claim_snapshot import prepare_claim_snapshot
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import WorkerClaimPoll
from tests.api.claim_support import LIMITS
from tests.api.deployment_cases import HARNESS, evaluator, skeleton_ir
from tests.api.worker_support import CAPABILITIES
from tests.db.closing import ConnectionLedger
from tests.db.seed import START
from tests.engine.cancellation_support import pending_cancellation
from tests.engine.claim_support import (
    HISTORY_LIMITS,
    SOURCE_LIMITS,
    UNCERTAINTY,
    WORKER_BYTES,
    ClaimCase,
    claim_case,
    state,
)
from tests.engine.graph_output_cases import child
from tests.engine.test_claim_snapshot import SELECTION, acquire
from tests.engine.test_worker_claim_poll import NativeClaimTransactions
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership, team_user

__all__ = ["evaluator"]


async def seed_account(
    database: Database,
    accounts: GraphAccounts,
    namespace_id: str,
    graph_id: str,
    run_id: str,
) -> None:
    async with database.transaction() as writer:
        revision = await accounts.set_enabled(
            writer, namespace_id, graph_id, True, START
        )
        await writer.execute(
            insert(accounts.bindings).values(
                run_id=run_id,
                graph_id=graph_id,
                revision=revision,
                created_at=START,
                updated_at=START,
            )
        )


def profile(case: ClaimCase) -> TeamExecution:
    query = case.query
    return TeamExecution(
        HARNESS,
        query.runtime,
        query.worker_id,
        query.incarnation_id,
        query.execution_domain_id,
        lambda: True,
    )


def worker(
    database: Database, case: ClaimCase, team: TeamExecution | None
) -> WorkerClaimPoll:
    return WorkerClaimPoll(
        database,
        {
            "local": replace(
                CAPABILITIES, default_stall_after=SELECTION.default_stall_after
            )
        },
        AuthorityClock(case.clock.now()),
        LIMITS,
        UNCERTAINTY,
        identifiers=case.identifiers,
        team=team,
    )


async def bound_case(
    database: Database, accounts: GraphAccounts, evaluator: Evaluator
) -> ClaimCase:
    ir = skeleton_ir()
    nodes = child(ir, "graph", "nodes")
    del nodes["approve"], nodes["gate"]
    child(nodes, "agent", "config")["tool_policy"] = {
        "allow": ["Bash"],
        "deny": ["apply_patch"],
    }
    case = await claim_case(database, evaluator, ir)
    scope = case.binding.run
    await seed_account(
        database, accounts, scope.namespace_id, scope.graph_id, scope.run_id
    )
    return case


@pytest.mark.asyncio
async def test_bound_claim_requires_confirmed_worker_and_rechecks_revocation(
    database: Database, accounts: GraphAccounts, evaluator: Evaluator
) -> None:
    ledger = ConnectionLedger(database)
    case = await bound_case(database, accounts, evaluator)
    scope = case.binding.run
    team = profile(case)
    assigned = worker(database, case, team)
    foreign = worker(database, case, replace(team, incarnation_id="other"))
    local = worker(database, case, None)
    query, principal = case.query, case.principal

    refused = await case.claim(database)
    wrong = await foreign.poll(query, principal)
    ordinary = await local.poll(query, principal)
    granted = await assigned.poll(query, principal)
    replayed = await assigned.replay(query, principal)
    with pytest.raises(ClaimAccessRejected):
        await local.replay(query, principal)
    before = await state(database)
    tracked = NativeClaimTransactions(database)
    tracked.pause_final_snapshot = True
    async with asyncio.timeout(15):
        pending = asyncio.create_task(assigned.replay(query, principal))
        try:
            await tracked.final_snapshot_entered.wait()
            async with database.transaction() as writer:
                await accounts.set_enabled(
                    writer, scope.namespace_id, scope.graph_id, False, START
                )
        finally:
            tracked.release_final_snapshot.set()
        with pytest.raises(ClaimAccessRejected) as rejection:
            await pending
    with pytest.raises(ClaimAccessRejected):
        await assigned.poll(query, principal)
    async with database.transaction() as writer:
        await accounts.set_enabled(
            writer, scope.namespace_id, scope.graph_id, True, START
        )
    with pytest.raises(ClaimAccessRejected):
        await assigned.replay(query, principal)
    after = await state(database)

    assert refused.outcome is ClaimOutcome.INELIGIBLE
    assert wrong is None
    assert ordinary is None
    assert granted is not None
    assert replayed.encode() == granted.encode()
    values = json.loads(granted.policy.payload)["execution_policy"]["values"]
    assert values["namespace"]["require_protected_execution"] is True
    assert values["node"]["tool_policy"] == {
        "allow": ["Bash"],
        "deny": ["apply_patch", "*"],
    }
    assert (
        json.loads(granted.immutable.payload)["resolved_config"]["tool_policy"]
        == values["node"]["tool_policy"]
    )
    assert rejection.value.reason == "stale"
    assert before == after
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["grant", "last_seen"])
async def test_profile_loss_during_grant_rolls_back_the_whole_claim(
    database: Database, accounts: GraphAccounts, evaluator: Evaluator, stage: str
) -> None:
    case = await bound_case(database, accounts, evaluator)
    active = asyncio.Event()
    active.set()
    assigned = worker(database, case, replace(profile(case), confirmed=active.is_set))
    before = await state(database)
    ledger = ConnectionLedger(database)
    engine = database.writer_engine.sync_engine

    def revoke(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if stage == "grant" and statement.startswith("INSERT INTO event "):
            active.clear()
        if (
            stage == "last_seen"
            and statement.startswith("UPDATE worker SET ")
            and "last_seen_at" in statement
        ):
            active.clear()

    event.listen(engine, "after_cursor_execute", revoke)
    try:
        with pytest.raises(ClaimAccessRejected) as rejected:
            await assigned.poll(case.query, case.principal)
    finally:
        event.remove(engine, "after_cursor_execute", revoke)
    after = await state(database)

    assert not active.is_set()
    assert rejected.value.reason == "stale"
    assert after == before
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [False, True])
async def test_profile_loss_on_connection_release_withholds_delivery(
    database: Database, accounts: GraphAccounts, evaluator: Evaluator, replay: bool
) -> None:
    case = await bound_case(database, accounts, evaluator)
    active = asyncio.Event()
    active.set()
    assigned = worker(database, case, replace(profile(case), confirmed=active.is_set))
    if replay:
        assert await assigned.poll(case.query, case.principal) is not None
    tracked = NativeClaimTransactions(database)
    engine = database.reader_engine if replay else database.writer_engine
    operation = assigned.replay if replay else assigned.poll

    def revoke(*args: object) -> None:
        if (replay and tracked.snapshots == 2) or tracked.writer_outcomes:
            active.clear()

    event.listen(engine.sync_engine, "checkin", revoke)
    try:
        with pytest.raises(ClaimAccessRejected) as rejected:
            await operation(case.query, case.principal)
    finally:
        event.remove(engine.sync_engine, "checkin", revoke)
    with pytest.raises(ClaimAccessRejected):
        await assigned.replay(case.query, case.principal)

    assert not active.is_set()
    assert rejected.value.reason == "stale"
    assert tracked.writer_outcomes == ([] if replay else ["commit"])
    assert tracked.ledger.outstanding == 0


@pytest.mark.asyncio
async def test_cancelled_grant_cannot_retry_after_revocation(
    database: Database, accounts: GraphAccounts, evaluator: Evaluator
) -> None:
    ledger = ConnectionLedger(database)
    case = await bound_case(database, accounts, evaluator)
    scope = case.binding.run
    team = profile(case)
    snapshot = prepare_claim_snapshot(
        await acquire(database, case.binding),
        case.pin,
        SELECTION,
        LIMITS.snapshot,
        team=team,
    )
    prepared = prepare_selected_claim(snapshot, None, None)
    before = await state(database)
    ready = asyncio.Event()

    async def tentative() -> ClaimOutcome:
        async with database.transaction() as writer:
            context = await case.context(writer)
            result = await claim_attempt(
                context,
                case.binding.attempt_id,
                case.query,
                case.principal,
                prepared,
                SOURCE_LIMITS,
                HISTORY_LIMITS,
                WORKER_BYTES,
                UNCERTAINTY,
                team=team,
            )
            if result.outcome is ClaimOutcome.GRANTED:
                ready.set()
                await asyncio.Future[None]()
            return result.outcome

    async with asyncio.timeout(10):
        task = asyncio.create_task(tentative())
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with database.transaction() as writer:
        await accounts.set_enabled(
            writer, scope.namespace_id, scope.graph_id, False, START
        )
    async with asyncio.timeout(10):
        result = await tentative()
    after = await state(database)

    assert result is ClaimOutcome.INELIGIBLE
    assert before == after
    assert ledger.outstanding == 0


@pytest.mark.asyncio
async def test_team_profile_cannot_take_a_personal_run(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    team = worker(database, case, profile(case))

    refused = await team.poll(case.query, case.principal)
    accepted = await case.claim(database)
    with pytest.raises(ClaimAccessRejected):
        await team.replay(case.query, case.principal)

    assert refused is None
    assert accepted.outcome is ClaimOutcome.GRANTED


@pytest.mark.asyncio
async def test_revoking_execution_does_not_take_cancellation_away_from_operator(
    database: Database, accounts: GraphAccounts
) -> None:
    case = await pending_cancellation(database)
    await seed_account(
        database, accounts, case.namespace_id, case.graph_id, case.run_id
    )
    viewer = team_user(case.principal, membership(case.namespace_id, viewer=True))
    operator = team_user(case.principal, membership(case.namespace_id, operator=True))
    async with database.transaction() as writer:
        await accounts.set_enabled(
            writer, case.namespace_id, case.graph_id, False, START
        )

    denied = await case.apply(viewer)
    cancelled = await case.apply(operator)
    retried = await case.apply(operator)
    _, events, _ = await case.snapshot()

    assert denied.outcome is CancellationOutcome.REFUSED
    assert cancelled.outcome is CancellationOutcome.APPLIED
    assert retried.outcome is CancellationOutcome.UNCHANGED
    assert events[-1]["actor"] == {
        "kind": "user",
        "owner": operator.owner,
        "token_id": operator.token_id,
    }
