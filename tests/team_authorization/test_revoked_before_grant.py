import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment import PreparedDeployment, prepare_graph_deployment
from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    attempt,
    attempt_claim_read_admission,
    attempt_dispatcher,
    event,
    graph_account_revision,
    namespace,
    node_instance,
    run_account,
)
from kora.engine.attempt_claims import ClaimOutcome, claim_attempt
from kora.engine.claim_selection import prepare_selected_claim
from kora.engine.claim_snapshot import prepare_claim_snapshot
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.engine.run_settlement import RunSettlementFailed
from kora.engine.staging_maintenance import StagingMaintenance, admit_staging_inventory
from kora.engine.worker_registration import recover_registration
from kora.graph import CompiledGraph, compile_graph
from kora.ir.checked_review import KINDS
from kora.ir.inbox import InboxStep
from tests.api.claim_support import LIMITS, admit_expiry_run
from tests.api.deployment_cases import (
    DEFAULT_POLICY,
    NAMESPACE,
    evaluator,
)
from tests.api.deployment_cases import SELECTION as DEPLOYMENT
from tests.db.closing import ConnectionLedger
from tests.db.seed import START, Seeder, fixed_randomness
from tests.engine.claim_support import (
    UNCERTAINTY,
    ClaimCase,
    claim_case_from_deployment,
    state,
    wait_for_claim_waiter,
)
from tests.engine.graph_output_cases import child
from tests.engine.test_claim_snapshot import SELECTION, acquire
from tests.scheduler.test_first_claim_scheduler import held_sql
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding
from tests.team_authorization.test_account_claim import profile, seed_account

__all__ = ["evaluator"]


@dataclass(frozen=True)
class Queued:
    case: ClaimCase
    maintenance: StagingMaintenance

    async def revoke(self) -> None:
        parent = self.case.binding.run
        async with self.maintenance.database.transaction() as writer:
            await GraphAccounts().set_enabled(
                writer, parent.namespace_id, parent.graph_id, False, START
            )

    async def settle(self) -> bool:
        return await self.maintenance.settle_marked(
            self.case.binding.run.run_id,
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
        )


@pytest.fixture
def shape() -> str:
    return "agent"


@pytest_asyncio.fixture
async def queued(
    database: Database, accounts: GraphAccounts, evaluator: Evaluator, shape: str
) -> AsyncGenerator[Queued]:
    ledger = ConnectionLedger(database)
    example = "checked-review" if shape == "checked" else "support-topic"
    compiled = compile_graph(Path("examples", example, "graph.py"))
    assert isinstance(compiled, CompiledGraph)
    ir = compiled.document
    graph = child(ir, "graph")
    graph["namespace"] = NAMESPACE
    nodes = child(graph, "nodes")
    if shape == "agent":
        nodes["agent"] = nodes.pop("classify")
        graph["params"] = {"type": "object"}
    if shape == "inbox":
        nodes["review"] = InboxStep(
            "classify", "review", "Accept the topic?"
        ).declaration()
    deployment = await prepare_graph_deployment(
        ir,
        GraphDeploymentSelectors(NAMESPACE, "support_topic", "support_topic"),
        replace(
            DEPLOYMENT,
            harness="codex",
            team_agent=True,
            recorded_codex=shape != "agent",
        ),
        DEFAULT_POLICY,
        evaluator,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    )
    assert isinstance(deployment, PreparedDeployment)
    case = await claim_case_from_deployment(database, deployment)
    parent = case.binding.run
    await seed_account(
        database, accounts, parent.namespace_id, parent.graph_id, parent.run_id
    )
    await admit_expiry_run(database, case, "60s")
    async with database.transaction() as writer:
        await writer.execute(update(node_instance).values(attempt_count=1))
        await writer.execute(update(namespace).values(policy={}, policy_revision=3))

    async def current(connection: AsyncConnection, lock: bool) -> bool:
        assert lock
        await recover_registration(connection, case.registration, case.principal)
        return True

    team = replace(
        profile(case),
        harness="codex",
        namespace_id=case.binding.run.namespace_id,
        current_registration=current,
    )
    yield Queued(
        case,
        StagingMaintenance(
            database,
            LIMITS.expiry,
            LIMITS.snapshot.sources.attempt_row,
            case.clock.now,
            case.identifiers,
            team.runtime,
            team=team,
            sources=LIMITS.snapshot.sources,
        ),
    )
    assert database.units_in_flight() == ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["classifier", "inbox", "checked"])
async def test_recorded_maintenance_settles_all_supported_queues(
    database: Database, queued: Queued, shape: str
) -> None:
    team = queued.maintenance.team
    assert team is not None
    case = queued.case
    run_id = case.binding.run.run_id

    def supervisor_matches(supervisor: object) -> bool:
        return supervisor is case

    async def deny_trial(connection: AsyncConnection, identity: str) -> bool:
        return False

    recorded = replace(
        team,
        recorded_profile="a" * 64,
        recorded_supervisor=supervisor_matches,
        recorded_claim=deny_trial,
    )
    assert recorded.checked_reviews
    queued = replace(queued, maintenance=replace(queued.maintenance, team=recorded))
    extra = {} if shape == "classifier" else {"review": "human_input"}
    if shape == "checked":
        extra.update(
            quote_source="command",
            route_quote="branch",
            manual_source_verification="command",
        )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.run_id == run_id)
            .values(node_path="classify")
        )
        for path, kind in extra.items():
            values = seed.node_values(run_id, path, "pending", True)
            await writer.execute(
                insert(node_instance).values(**(values | {"kind": kind}))
            )
    await queued.revoke()

    async with database.read_snapshot() as reader:
        unrecorded = await admit_staging_inventory(reader, run_id)
        as_checked = await admit_staging_inventory(
            reader, run_id, checked_reviews=True, expected_nodes=KINDS
        )
    changed = await queued.settle()
    repeated = await queued.settle()
    saved = await state(database)

    assert unrecorded is (shape != "checked")
    assert as_checked is (shape == "checked")
    assert changed
    assert not repeated
    assert saved["run"][0]["status"] == "cancelled"
    assert not saved["run"][0]["needs_scheduling"]
    assert saved["attempt"][0]["status"] == "cancelled"
    assert {row["node_path"]: row["status"] for row in saved["node_instance"]} == {
        path: "cancelled" for path in ("classify", *extra)
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"extra": "agent"},
        {"extra": "command"},
        {"extra": "branch"},
        {
            "substitution": "command",
            "route_quote": "branch",
            "manual_source_verification": "command",
            "review": "human_input",
        },
    ],
)
async def test_recorded_inventory_refuses_unrelated_successor(
    database: Database, queued: Queued, extra: dict[str, str]
) -> None:
    run_id = queued.case.binding.run.run_id
    async with database.transaction() as writer:
        seed = Seeder(writer)
        for path, kind in extra.items():
            values = seed.node_values(run_id, path, "pending", True)
            await writer.execute(
                insert(node_instance).values(**(values | {"kind": kind}))
            )

        admitted = await admit_staging_inventory(writer, run_id, checked_reviews=True)

        assert not admitted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    [
        "binding",
        "permissions",
        "dispatcher",
        "history",
        "recovery",
        "request",
        "sources",
        "input_sizes",
        "owner",
        "extra_node",
    ],
)
async def test_incomplete_proof_preserves_the_entire_queue(
    database: Database, queued: Queued, evidence: str
) -> None:
    case = queued.case
    binding = case.binding
    team = queued.maintenance.team
    assert team is not None
    await queued.revoke()
    async with database.transaction() as writer:
        seed = Seeder(writer)
        if evidence == "binding":
            await writer.execute(delete(run_account))
        elif evidence == "permissions":
            await writer.execute(
                update(graph_account_revision)
                .where(graph_account_revision.c.revision == 2)
                .values(permissions={})
            )
        elif evidence == "dispatcher":
            await writer.execute(
                insert(attempt_dispatcher).values(
                    id=seed.new_id(),
                    attempt_id=binding.attempt_id,
                    execution_domain_id=team.execution_domain_id,
                    worker_id=team.worker_id,
                    incarnation_id=team.incarnation_id,
                    lease_epoch=1,
                    mode="execute",
                    granted_at=START,
                    closed_at=START,
                    **seed.stamps(),
                )
            )
        elif evidence == "history":
            await writer.execute(update(attempt).values(grant_history_count=1))
        elif evidence == "recovery":
            await writer.execute(update(attempt).values(recovery_version=1))
        elif evidence == "request":
            await writer.execute(update(attempt).values(execution_request={}))
        elif evidence == "sources":
            await writer.execute(
                update(attempt_claim_read_admission).values(source_revision=2)
            )
        elif evidence == "input_sizes":
            await writer.execute(
                update(attempt_claim_read_admission).values(
                    input_bindings_native_bytes=0, input_bindings_transport_bytes=0
                )
            )
        elif evidence == "owner":
            await writer.execute(
                update(node_instance).values(current_attempt_id=seed.new_id())
            )
        else:
            await seed.node(binding.run.run_id, "other")
    before = await state(database)

    changed = await queued.settle()
    after = await state(database)

    assert not changed
    assert before == after


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["personal", "unavailable", "foreign"])
async def test_only_the_available_team_profile_can_cancel(
    database: Database, queued: Queued, mode: str
) -> None:
    await queued.revoke()
    team = queued.maintenance.team
    assert team is not None
    if mode == "personal":
        maintenance = replace(queued.maintenance, personal_codex=True, team=None)
    elif mode == "unavailable":
        maintenance = replace(
            queued.maintenance, team=replace(team, confirmed=lambda: False)
        )
    else:
        maintenance = replace(
            queued.maintenance,
            team=replace(team, namespace_id=queued.case.identifiers.new()),
        )
    before = await state(database)

    changed = await replace(queued, maintenance=maintenance).settle()
    after = await state(database)

    assert not changed
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize("crossing", [True, False])
async def test_run_deadline_wins_over_revocation(
    database: Database, queued: Queued, crossing: bool
) -> None:
    await queued.revoke()
    cutoff = START + timedelta(seconds=60)
    observations = iter((START, cutoff) if crossing else (cutoff,))
    maintenance = replace(queued.maintenance, clock=lambda: next(observations, cutoff))
    queued = replace(queued, maintenance=maintenance)

    changed = await queued.settle()
    saved = await state(database)

    assert changed
    assert saved["run"][0]["status"] == "failed"
    assert saved["run"][0]["deadline_expired_at"] == cutoff
    assert saved["attempt"][0]["cancel_cause"] == "timeout"
    assert saved["attempt"][0]["status"] == "cancelled"
    assert "run.cancelled" not in [item["kind"] for item in saved["event"]]


@pytest.mark.asyncio
async def test_last_event_failure_rolls_back_then_retry_cancels_only_once(
    database: Database, queued: Queued
) -> None:
    await queued.revoke()
    parent = queued.case.binding.run
    queued.case.clock.advance(1)
    clock = queued.case.clock.now
    ids = IdentifierGenerator(clock, fixed_randomness(500))
    collision = IdentifierGenerator(clock, fixed_randomness(500))
    collision.new()
    collision.new()
    async with database.transaction() as writer:
        await writer.execute(
            insert(event).values(
                id=collision.new(),
                namespace_id=parent.namespace_id,
                run_id=parent.run_id,
                kind="run.created",
                actor={},
                payload={},
                at=START,
                **Seeder(writer).stamps(),
            )
        )
    before = await state(database)
    failing = replace(queued, maintenance=replace(queued.maintenance, identifiers=ids))

    with pytest.raises(RunSettlementFailed):
        await failing.settle()
    rolled_back = await state(database)
    changed = await queued.settle()
    repeated = await queued.settle()
    saved = await state(database)

    assert rolled_back == before
    assert changed
    assert not repeated
    assert not saved["run"][0]["needs_scheduling"]
    assert (
        saved["run"][0]["status"] == saved["node_instance"][0]["status"] == "cancelled"
    )
    assert saved["attempt"][0]["status"] == "cancelled"
    assert saved["attempt"][0]["cancel_cause"] == "cancel"
    assert saved["attempt"][0]["execution_state"] == "not_started"
    assert saved["attempt_dispatcher"] == []
    events = [row for row in saved["event"] if str(row["kind"]).endswith(".cancelled")]
    assert [row["kind"] for row in events] == [
        "attempt.cancelled",
        "node.cancelled",
        "run.cancelled",
    ]
    assert all(
        row["actor"] == {"kind": "system", "component": "scheduler"} for row in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("grant_first", [True, False])
async def test_first_grant_and_revocation_have_one_winner(
    database: Database, queued: Queued, grant_first: bool
) -> None:
    case = queued.case
    team = queued.maintenance.team
    assert team is not None
    snapshot = prepare_claim_snapshot(
        await acquire(database, case.binding),
        case.pin,
        SELECTION,
        LIMITS.snapshot,
        team=team,
    )
    prepared = prepare_selected_claim(snapshot, None, None)

    async def grant(writer: AsyncConnection) -> ClaimOutcome:
        decision = await claim_attempt(
            await case.context(writer),
            case.binding.attempt_id,
            case.query,
            case.principal,
            prepared,
            LIMITS.snapshot.sources,
            LIMITS.history,
            LIMITS.worker_bytes,
            UNCERTAINTY,
            team=team,
        )
        return decision.outcome

    async def contend() -> ClaimOutcome:
        async with database.transaction() as writer:
            return await grant(writer)

    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        if grant_first:
            async with database.transaction() as writer:
                outcome = await grant(writer)
                change = tasks.create_task(queued.revoke())
                await wait_for_claim_waiter(database)
            await change
            cancelled = await queued.settle()
        else:
            await queued.revoke()
            async with held_sql(
                database.writer_engine,
                lambda sql, _: sql.startswith("UPDATE attempt SET "),
            ) as (updated, release):
                closing = tasks.create_task(queued.settle())
                await updated.wait()
                competing = tasks.create_task(contend())
                await wait_for_claim_waiter(database)
                release.set()
                cancelled = await closing
                outcome = await competing
    saved = await state(database)

    assert cancelled is not grant_first
    assert outcome is (ClaimOutcome.GRANTED if grant_first else ClaimOutcome.INELIGIBLE)
    assert len(saved["attempt_dispatcher"]) == int(grant_first)
    assert saved["attempt"][0]["status"] == ("claimed" if grant_first else "cancelled")
    assert saved["run"][0]["status"] == ("running" if grant_first else "cancelled")
    kinds = [item["kind"] for item in saved["event"]]
    assert kinds.count("attempt.claimed") == int(grant_first)
    assert kinds.count("attempt.cancelled") == int(not grant_first)


@pytest.mark.asyncio
async def test_profile_loss_before_commit_rolls_back_revocation(
    database: Database, queued: Queued
) -> None:
    await queued.revoke()
    active = asyncio.Event()
    active.set()
    team = queued.maintenance.team
    assert team is not None
    maintenance = replace(
        queued.maintenance, team=replace(team, confirmed=active.is_set)
    )
    before = await state(database)

    async with (
        asyncio.timeout(15),
        asyncio.TaskGroup() as tasks,
        held_sql(
            database.writer_engine, lambda sql, _: sql.startswith("INSERT INTO event ")
        ) as (written, release),
    ):
        closing = tasks.create_task(replace(queued, maintenance=maintenance).settle())
        await written.wait()
        active.clear()
        release.set()
        changed = await closing
    after = await state(database)
    retried = await queued.settle()

    assert not changed
    assert after == before
    assert retried
