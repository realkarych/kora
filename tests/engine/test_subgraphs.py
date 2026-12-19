import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select, update

from kora.db.connection import Database
from kora.db.tables import (
    artifact_lineage,
    artifact_version,
    attempt,
    attempt_dispatcher,
    node_instance,
)
from kora.engine.agent_completion import (
    AgentCompletionRefused,
    record_attempt_completion,
)
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.expiry import observe_attempt_expiry
from kora.engine.expiry_context import ExpiryState
from kora.ir import ErrorClass
from kora.scheduler.loop import subgraph_tick
from tests.engine.graph_output_cases import child
from tests.engine.join_support import join_ir, prepared_graph_case
from tests.engine.subgraph_support import Loop, loop_case, loop_ir
from tests.engine.test_agent_completion import REQUEST, closed_grant
from tests.engine.test_join_readiness import EMPTY, ONE


async def first_iteration(loop: Loop) -> None:
    assert await loop.step()
    assert await loop.step()
    await loop.finish("loop@1.seed")
    assert await loop.step()
    await loop.finish("loop@1.find", b'{"left":true,"stop":false}')
    assert await loop.step()
    assert await loop.step()
    assert await loop.step()
    await loop.finish("loop@1.left")


@pytest.mark.asyncio
async def test_exit_and_downstream_after_restart(database: Database) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)

    assert await loop.step()
    assert await loop.step()
    await database.close()
    reopened = Database(database.settings)
    try:
        loop = replace(loop, database=reopened)
        assert await loop.step()
        await loop.finish("loop@2.find", b'{"left":false,"stop":true}')
        assert await loop.step()
        assert await loop.step()
        assert await loop.step()
        await loop.finish("loop@2.right")
        assert await loop.step()
        assert await loop.step()
        await loop.finish("loop@2.end")
        assert await loop.step()
        assert await loop.step()
        await loop.finish("after")
        assert await loop.step()
        saved, rows, events = await loop.graph.promotion.snapshot(reopened)
        capacity = await loop.graph.capacity(reopened)
        async with reopened.read_transaction() as reader:
            links = (
                await reader.execute(
                    select(
                        artifact_lineage.c.consumed_artifact_version_id,
                        artifact_lineage.c.relation,
                    )
                    .join(
                        artifact_version,
                        artifact_version.c.id == artifact_lineage.c.artifact_version_id,
                    )
                    .join(
                        node_instance,
                        node_instance.c.id == artifact_version.c.node_instance_id,
                    )
                    .where(
                        node_instance.c.node_path == "loop@2.find",
                        artifact_lineage.c.input_name == "prior",
                    )
                )
            ).all()
    finally:
        await reopened.close()

    nodes = {row["node_path"]: row for row in rows}
    assert saved["status"] == "succeeded"
    assert nodes["loop"]["subgraph_attempt"] == 2
    assert nodes["loop@1.decide"]["branch_selection"] == ["left"]
    assert nodes["loop@2.decide"]["branch_selection"] == ["right"]
    assert (
        nodes["loop@1.right"]["status"] == nodes["loop@2.left"]["status"] == "skipped"
    )
    assert "loop@2.seed" not in nodes
    assert (
        nodes["loop@1.find"]["consumed_versions"]
        == nodes["loop@2.find"]["consumed_versions"]
    )
    assert nodes["after"]["status"] == "succeeded"
    assert len(links) == 2
    assert {link.relation for link in links} == {"reused_invariant"}
    assert nodes["loop@1.find"]["consumed_versions"] == {
        "prior": links[0].consumed_artifact_version_id
    }
    assert links[0] == links[1]
    assert capacity == EMPTY
    assert sum(row["kind"] == "run.succeeded" for row in events) == 1


@pytest.mark.asyncio
async def test_attempt_limit_fails_wrapper_and_stops_downstream(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    for _ in range(3):
        assert await loop.step()
    await loop.finish("loop@2.find", b'{"left":false,"stop":false}')
    for _ in range(3):
        assert await loop.step()
    await loop.finish("loop@2.right")

    changes = [await loop.step() for _ in range(5)]
    saved, rows, events = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    nodes = {row["node_path"]: row for row in rows}
    assert changes == [True, True, True, True, False]
    assert saved["status"] == nodes["loop"]["status"] == "failed"
    assert nodes["after"]["status"] == "upstream_failed"
    assert not any(str(path).startswith("loop@3.") for path in nodes)
    assert nodes["loop"]["subgraph_attempt"] == 2
    assert nodes["loop@2.exit"]["branch_selection"] == []
    assert capacity == EMPTY
    assert sum(row["kind"] == "run.failed" for row in events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_cancel_only_releases_proven_undispatched_capacity(
    database: Database, granted: bool
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    if granted:
        await loop.start("loop@1.seed")

    cancelled = await loop.step(cancel=True)
    repeated = await loop.step(cancel=True)
    saved, rows, events = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)
    async with database.read_transaction() as reader:
        physical = (
            await reader.execute(
                select(
                    attempt.c.desired_state,
                    attempt.c.cancel_cause,
                    attempt.c.recovery_required,
                )
            )
        ).one()

    assert cancelled
    assert not repeated
    assert saved["status"] == "cancelled"
    assert all(row["status"] == "cancelled" for row in rows)
    assert tuple(physical) == ("cancel", "cancel", granted)
    assert capacity == (ONE if granted else EMPTY)
    assert sum(row["kind"] == "run.cancelled" for row in events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_deadline_latched_at_equality_before_or_after_grant(
    database: Database, granted: bool
) -> None:
    loop = await loop_case(database, timeout="2s")
    assert await loop.step()
    assert await loop.step()
    case = await loop.queued("loop@1.seed")
    if granted:
        await loop.start("loop@1.seed")
    loop.graph.promotion.clock.advance(2)

    if granted:
        async with database.transaction() as writer:
            expired = (
                await observe_attempt_expiry(
                    await case.context(writer), case.binding.attempt_id
                )
                is ExpiryState.EXPIRED
            )
    else:
        expired = (await case.claim(database)).outcome is ClaimOutcome.EXPIRE
    loop.graph.promotion.clock.advance(-1)
    changed = await loop.step()
    _, rows, _ = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    nodes = {row["node_path"]: row for row in rows}
    assert expired
    assert changed
    assert nodes["loop"]["status"] == "failed"
    assert nodes["loop"]["deadline_expired_at"] is not None
    assert nodes["loop@1.seed"]["status"] == "cancelled"
    assert capacity == (ONE if granted else EMPTY)


@pytest.mark.asyncio
async def test_racing_schedulers_do_not_duplicate_iteration_or_admission(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    assert await loop.step()
    scheduler = loop.scheduler
    run_id = loop.graph.promotion.run_id
    deadline = asyncio.get_running_loop().time() + 10
    plan = await scheduler.prepare(run_id, deadline)
    assert plan is not None

    await asyncio.gather(
        *(scheduler.apply(run_id, plan, deadline, lambda: False) for _ in range(2))
    )
    await asyncio.gather(loop.step(), loop.step())
    _, rows, events = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    paths = [row["node_path"] for row in rows]
    assert len(paths) == len(set(paths))
    assert paths.count("loop@2.find") == 1
    assert "loop@2.seed" not in paths
    assert (
        sum(
            row["kind"] == "node.running"
            and row["node_instance_id"] == loop.graph.ids["loop"]
            for row in events
        )
        == 2
    )
    assert capacity == ONE


@pytest.mark.asyncio
async def test_replay_and_crash_recovery_in_second_iteration(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    for _ in range(3):
        assert await loop.step()
    case, delivery = await loop.start("loop@2.find")
    await database.close()
    reopened = Database(database.settings)
    try:
        loop = replace(loop, database=reopened)
        promotion = loop.graph.promotion
        owner = loop.scheduler.admission
        tick = subgraph_tick(owner, loop.read, page_size=2)

        replay = await case.replay(reopened)
        async with reopened.read_transaction() as reader:
            lease = await reader.scalar(
                select(attempt.c.lease_until).where(
                    attempt.c.id == case.binding.attempt_id
                )
            )
        assert lease is not None
        promotion.clock.moment = lease
        await tick.recover(lambda: False)
        await tick.recover(lambda: False)
        changed = await tick(lambda: False)
        _, rows, events = await promotion.snapshot(reopened)
        capacity = await loop.graph.capacity(reopened)
        async with reopened.read_transaction() as reader:
            grants = (
                await reader.execute(
                    select(attempt_dispatcher.c.id).where(
                        attempt_dispatcher.c.attempt_id == case.binding.attempt_id
                    )
                )
            ).all()
            physical = (
                await reader.execute(
                    select(
                        attempt.c.lease_owner,
                        attempt.c.recovery_required,
                        attempt.c.execution_state,
                    ).where(attempt.c.id == case.binding.attempt_id)
                )
            ).one()
    finally:
        await reopened.close()

    assert replay.delivery is not None
    assert replay.delivery.encode() == delivery.encode()
    assert not changed
    assert tuple(physical) == (None, True, "unknown")
    assert len(grants) == 1
    assert capacity == ONE
    assert sum(row["kind"] == "attempt.recovery_required" for row in events) == 1
    assert sum(row["node_path"] == "loop@2.find" for row in rows) == 1
    assert not any(str(row["node_path"]).startswith("loop@3.") for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["no_shutdown", "fake_runtime"])
async def test_cancel_releases_only_after_verified_cleanup(
    database: Database, fault: str
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    case, delivery = await loop.start("loop@1.seed")
    snapshot = (await case.prepare(database)).snapshot
    assert await loop.step(cancel=True)

    with pytest.raises(AgentCompletionRefused):
        async with closed_grant(
            database, case, delivery.system, ordinary=True, fault=fault
        ) as (
            authority,
            current,
        ):
            await record_attempt_completion(
                authority,
                current,
                REQUEST,
                None,
                None,
                "agent",
                False,
                subgraph_claim=snapshot,
            )
    before = await loop.graph.capacity(database)
    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started", seal=False
    ) as (
        authority,
        current,
    ):
        await record_attempt_completion(
            authority,
            current,
            None,
            None,
            None,
            "agent",
            False,
            subgraph_claim=snapshot,
        )
    after = await loop.graph.capacity(database)
    saved, _, events = await loop.graph.promotion.snapshot(database)

    assert before == ONE
    assert after == EMPTY
    assert saved["status"] == "cancelled"
    assert sum(row["kind"] == "attempt.cancelled" for row in events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_poll_after_worker_crash_only_grants_recovery(
    database: Database, cancel: bool
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    case = await loop.queued("loop@1.seed")
    first = await case.poller(database).poll(case.query, case.principal)
    assert first is not None
    if cancel:
        assert await loop.step(cancel=True)
    case.clock.advance(120)
    fresh = case.query.model_copy(update={"claim_id": "recovery"})

    poller = case.poller(database)
    for _ in range(3):
        recovered = await poller.poll(fresh, case.principal)
        if recovered is not None:
            break
    else:
        pytest.fail("No recovery grant after cursor wrap and grant history maintenance")
    replay = await poller.replay(fresh, case.principal)
    capacity = await loop.graph.capacity(database)

    assert first.system.mode == "execute"
    assert recovered is not None
    assert recovered.system.attempt_id == first.system.attempt_id
    assert recovered.system.lease_epoch == first.system.lease_epoch + 1
    assert recovered.system.mode == "recover"
    assert recovered.encode() == replay.encode()
    assert capacity == ONE


@pytest.mark.asyncio
async def test_mismatched_output_does_not_commit_a_route(database: Database) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)

    async def wrong_bytes(identity: str) -> bytes:
        return b'{"left":true,"stop":true}'

    scheduler = replace(loop.scheduler, read_output=wrong_bytes)

    changed = await scheduler.process(
        loop.graph.promotion.run_id,
        deadline=asyncio.get_running_loop().time() + 10,
        stopped=lambda: False,
    )
    _, rows, _ = await loop.graph.promotion.snapshot(database)

    nodes = {row["node_path"]: row for row in rows}
    assert not changed
    assert nodes["loop@1.exit"]["branch_selection"] is None
    assert nodes["loop@1.exit"]["status"] == "pending"
    assert nodes["loop"]["subgraph_attempt"] == 1


@pytest.mark.asyncio
async def test_saved_exit_must_still_own_its_consumed_version(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    assert await loop.step()
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.node_path == "loop@1.exit")
            .values(consumed_versions={})
        )

    changed = await loop.step()
    _, rows, _ = await loop.graph.promotion.snapshot(database)

    assert not changed
    assert not any(str(row["node_path"]).startswith("loop@2.") for row in rows)


@pytest.mark.asyncio
async def test_scheduler_tick_handles_body_and_terminal_sweeps(
    database: Database,
) -> None:
    loop = await loop_case(database)
    tick = subgraph_tick(loop.scheduler.admission, loop.read, page_size=2)

    expanded = await tick(lambda: False)
    admitted = await tick(lambda: False)
    before = await loop.graph.capacity(database)
    cancelled = await loop.step(cancel=True)
    await tick(lambda: False)
    saved, rows, _ = await loop.graph.promotion.snapshot(database)
    after = await loop.graph.capacity(database)

    assert expanded
    assert admitted
    assert before == ONE
    assert cancelled
    assert saved["status"] == "cancelled"
    assert not saved["needs_scheduling"]
    assert after == EMPTY
    assert all(row["status"] == "cancelled" for row in rows)


@pytest.mark.asyncio
async def test_failed_route_immediately_fences_a_queued_sibling(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    sibling = child(
        join_ir("all_success", optional=False, slots=2, routed=False),
        "graph",
        "nodes",
        "right",
    )
    child(raw, "graph", "subgraphs", "trial", "nodes")["sibling"] = sibling
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    await first_iteration(loop)
    queued = await loop.queued("loop@1.sibling")
    prepared = await queued.prepare(database)

    selected = await loop.step()
    async with database.transaction() as writer:
        stale = await queued.apply(writer, prepared)
    capacity = await graph.capacity(database)
    _, rows, _ = await graph.promotion.snapshot(database)

    assert selected
    assert stale.outcome is ClaimOutcome.INELIGIBLE
    assert capacity == EMPTY
    assert {row["node_path"]: row["status"] for row in rows}[
        "loop@1.sibling"
    ] == "cancelled"


@pytest.mark.asyncio
async def test_tick_reconciles_earlier_body_attempt_timeout(database: Database) -> None:
    raw = loop_ir(2, "10m")
    child(raw, "graph", "subgraphs", "trial", "nodes", "seed")["limits"] = {
        "timeout": "1s"
    }
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    tick = subgraph_tick(loop.scheduler.admission, loop.read)
    assert await tick(lambda: False)
    assert await tick(lambda: False)
    case, delivery = await loop.start("loop@1.seed")
    snapshot = (await case.prepare(database)).snapshot
    case.clock.advance(1)

    expired = await tick(lambda: False)
    before = await graph.capacity(database)
    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started", seal=False
    ) as (context, current):
        await record_attempt_completion(
            context, current, None, None, None, "agent", False, subgraph_claim=snapshot
        )
    after = await graph.capacity(database)
    _, rows, _ = await graph.promotion.snapshot(database)
    async with database.read_transaction() as reader:
        result = (
            await reader.execute(select(attempt.c.status, attempt.c.error_class))
        ).one()

    nodes = {row["node_path"]: row for row in rows}
    assert expired
    assert nodes["loop@1.seed"]["status"] == "failed"
    assert nodes["loop"]["deadline_expired_at"] is None
    assert before == ONE
    assert after == EMPTY
    assert tuple(result) == ("failed", "timeout")


@pytest.mark.asyncio
async def test_cancel_releases_top_level_grant_in_a_subgraph_run(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    del child(raw, "graph", "nodes", "after")["depends_on"]
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    assert await loop.step()
    assert await loop.step()
    case, delivery = await loop.start("after")
    snapshot = (await case.prepare(database)).snapshot

    cancelled = await loop.step(cancel=True)
    before = await graph.capacity(database)
    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started", seal=False
    ) as (context, current):
        await record_attempt_completion(
            context, current, None, None, None, "agent", False, subgraph_claim=snapshot
        )
    after = await graph.capacity(database)

    assert cancelled
    assert before == ONE
    assert after == EMPTY


@pytest.mark.asyncio
async def test_foreign_run_plan_cannot_use_another_runs_parameters(
    database: Database,
) -> None:
    loop = await loop_case(database)
    scheduler = loop.scheduler
    run_id = loop.graph.promotion.run_id
    deadline = asyncio.get_running_loop().time() + 10
    plan = await scheduler.prepare(run_id, deadline)
    assert plan is not None
    foreign = replace(plan, run_id=loop.graph.promotion.identifiers.new())

    changed = await scheduler.apply(run_id, foreign, deadline, lambda: False)
    _, rows, _ = await loop.graph.promotion.snapshot(database)

    assert not changed.changed
    assert {row["node_path"] for row in rows} == {"loop", "after"}


@pytest.mark.asyncio
async def test_body_worker_failure_cannot_start_a_new_iteration(
    database: Database,
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    case, delivery = await loop.start("loop@1.seed")
    snapshot = (await case.prepare(database)).snapshot

    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started"
    ) as (context, current):
        await record_attempt_completion(
            context,
            current,
            REQUEST,
            None,
            ErrorClass.HARNESS_ERROR,
            "agent",
            False,
            subgraph_claim=snapshot,
        )
    for _ in range(10):
        if not await loop.step():
            break
    saved, rows, _ = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    nodes = {row["node_path"]: row for row in rows}
    assert saved["status"] == nodes["loop"]["status"] == "failed"
    assert nodes["loop"]["subgraph_attempt"] == 1
    assert nodes["after"]["status"] == "upstream_failed"
    assert capacity == EMPTY


@pytest.mark.asyncio
async def test_run_expiry_closes_ungranted_body_before_mark_retirement(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    child(raw, "runtime")["limits"] = {"timeout": "1s"}
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    assert await loop.step()
    assert await loop.step()
    graph.promotion.clock.advance(1)

    expired = await loop.step()
    tick = subgraph_tick(loop.scheduler.admission, loop.read)
    await tick(lambda: False)
    saved, rows, _ = await graph.promotion.snapshot(database)
    capacity = await graph.capacity(database)

    assert expired
    assert saved["status"] == "failed"
    assert not saved["needs_scheduling"]
    assert all(row["status"] == "cancelled" for row in rows)
    assert capacity == EMPTY


@pytest.mark.asyncio
async def test_generic_sweep_cannot_bypass_an_unsupported_wrapper(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    del child(raw, "graph", "nodes", "after")["depends_on"]
    child(raw, "graph", "nodes", "loop")["limits"] = {"timeout": "1s"}
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    tick = subgraph_tick(loop.scheduler.admission, loop.read)

    await tick(lambda: False)
    _, rows, _ = await graph.promotion.snapshot(database)
    capacity = await graph.capacity(database)

    assert len(rows) == 2
    assert all(row["status"] == "pending" for row in rows)
    assert capacity == EMPTY
