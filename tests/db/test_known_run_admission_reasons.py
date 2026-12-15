import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import PhysicalWorkRejected
from kora.db.graph_run_observation import read_graph_run_observations
from kora.db.known_run_observation import KnownRunObservation, read_known_run_usage
from kora.db.tables import attempt, wait
from kora.db.types import JsonObject
from kora.engine.admission_wait import AdmissionWaitState
from kora.engine.admission_wait_reason import admission_wait_reason
from kora.engine.attempt_admission import AttemptAdmissionState, admit_attempt
from kora.engine.attempt_capacity import PreparedGraphCaps
from kora.engine.graph_resource_references import GraphResourceScope
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.engine.admission_wait_support import INTERVAL, LIMITS, admission_case
from tests.engine.attempt_admission_support import attempt_admission_case
from tests.engine.expiry_support import expiry_context
from tests.engine.test_admission_wait_reason import OBSERVATIONS

GLOBAL = "global.max_running_attempts"
RECOVERY = "execution_recovery"
EMPTY = {
    GLOBAL: 0,
    "namespace.max_running_attempts": 0,
    "graph.max_running_nodes": 0,
    "graph.max_running_runs": 0,
    "runtime.max_concurrent": 0,
    RECOVERY: 0,
}


def reason_for(
    namespace: str, run: RunningRun, index: int, runtime: str = "\\" * 255
) -> JsonObject:
    return admission_wait_reason(
        OBSERVATIONS[index],
        GraphResourceScope(namespace, run.graph_id, run.version_id),
        runtime,
        START,
    )


async def insert_reason(
    seed: Seeder,
    key: str,
    path: str,
    reason: JsonObject | None,
    *,
    kind: str = "admission",
    status: str = "open",
    top: bool = True,
) -> str:
    node = await seed.node(key, path, "waiting", top)
    identity = seed.new_id()
    await seed.connection.execute(
        insert(wait).values(
            id=identity,
            node_instance_id=node,
            kind=kind,
            status=status,
            reason=reason,
            wake_at=START,
            **seed.stamps(),
        )
    )
    return identity


async def inspect_reasons(
    reader: AsyncConnection, namespace: str, key: str, budget: Allowance
) -> KnownRunObservation:
    saved = await read_known_run_usage(
        reader, namespace, key, budget, include_admission_reasons=True
    )
    assert saved is not None
    facts = saved.observation
    counts = facts.waits.admission_reasons
    assert counts is not None
    assert sum(counts.values()) == facts.waits.counts["admission"]
    return facts


@pytest.mark.asyncio
async def test_known_run_admission_reasons_follow_refresh(database: Database) -> None:
    case = await admission_case(database)
    ns = case.promotion.scope.namespace_id
    key = case.promotion.run_id
    async with database.transaction() as writer:
        assert (
            await case.apply(await case.context(writer)) is AdmissionWaitState.CREATED
        )
    [original] = await case.saved_waits(database)

    async with snapshot(database) as (reader, budget):
        before = await inspect_reasons(reader, ns, key, budget)
        assert before.waits.admission_reasons == EMPTY | {GLOBAL: 1}
        case.promotion.clock.advance(1)
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == case.blocker)
                .values(recovery_required=True)
            )
            state = await case.apply(await case.context(writer), str(original["id"]))
            assert state is AdmissionWaitState.REFRESHED
        assert await inspect_reasons(reader, ns, key, budget) == before
    [refreshed] = await case.saved_waits(database)
    assert refreshed["id"] == original["id"]
    assert refreshed["reason"] != original["reason"]
    async with snapshot(database) as (reader, budget):
        current = await inspect_reasons(reader, ns, key, budget)
        assert current.waits.admission_reasons == EMPTY | {RECOVERY: 1}
        assert current.waits.recheck_at == START + 2 * INTERVAL
        assert current.recovery.count == 1
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == case.blocker)
            .values(recovery_required=False)
        )
    async with snapshot(database) as (reader, budget):
        held = await inspect_reasons(reader, ns, key, budget)
        assert held.recovery.count == 0
        assert held.waits.admission_reasons == current.waits.admission_reasons

    case.promotion.clock.advance(9)
    async with database.transaction() as writer:
        state = await case.apply(await case.context(writer), str(original["id"]))
        assert state is AdmissionWaitState.EXPIRED
    async with snapshot(database) as (reader, budget):
        closed = await inspect_reasons(reader, ns, key, budget)
        assert closed.waits.admission_reasons == EMPTY
        assert closed.waits.recheck_at is None


@pytest.mark.asyncio
async def test_successful_admission_drops_current_reason(database: Database) -> None:
    case = await attempt_admission_case(database)
    ns = case.promotion.scope.namespace_id
    key = case.promotion.run_id
    prepared = case.prepare()
    caps = PreparedGraphCaps(case.promotion.scope, None, None)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await seed.attempt(await seed.node(key, "historical"), "created")

    async with database.transaction() as writer:
        blocked = await admit_attempt(
            await expiry_context(writer, case.promotion),
            prepared,
            LIMITS,
            caps,
            global_limit=1,
            runtime_limit=None,
            interval=INTERVAL,
        )
    assert blocked is AttemptAdmissionState.WAITING
    async with snapshot(database) as (reader, budget):
        identity = await reader.scalar(select(wait.c.id))
        assert isinstance(identity, str)
        assert (
            await inspect_reasons(reader, ns, key, budget)
        ).waits.admission_reasons == EMPTY | {GLOBAL: 1}
    case.promotion.clock.advance(1)
    async with database.transaction() as writer:
        admitted = await admit_attempt(
            await expiry_context(writer, case.promotion),
            prepared,
            LIMITS,
            caps,
            global_limit=2,
            runtime_limit=None,
            interval=INTERVAL,
            expected_wait_id=identity,
            periodic_recheck=True,
        )

    assert admitted is AttemptAdmissionState.QUEUED
    async with snapshot(database) as (reader, budget):
        assert (
            await reader.scalar(select(wait.c.status).where(wait.c.id == identity))
            == "satisfied"
        )
        assert (
            await inspect_reasons(reader, ns, key, budget)
        ).waits.admission_reasons == EMPTY


@pytest.mark.asyncio
async def test_known_run_admission_reasons_are_scoped(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        item, sibling = await select_runs(seed, ns, 2)
        other = await seed.namespace("other")
        (foreign,) = await select_runs(seed, other, 1)
        key = item.run_id
        for index in range(6):
            await insert_reason(
                seed, key, f"body@2.node{index}", reason_for(ns, item, index), top=False
            )
        await insert_reason(seed, key, "other_recovery", reason_for(ns, item, 5))
        await insert_reason(seed, key, "timer", None, kind="timer")
        await insert_reason(seed, key, "closed", None, status="satisfied")
        await insert_reason(seed, sibling.run_id, "root", None)
        await insert_reason(seed, foreign.run_id, "root", None)
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as missing:
            assert (
                await read_known_run_usage(
                    reader, other, key, budget, include_admission_reasons=True
                )
                is None
            )
        assert not any("reason" in sql for sql, _ in missing)
        with executed_queries(reader) as observed:
            facts = await inspect_reasons(reader, ns, key, budget)
    assert facts.waits.admission_reasons == dict.fromkeys(EMPTY, 1) | {RECOVERY: 2}
    assert facts.activity.admission_waits == 1
    assert facts.recovery.count == 0
    assert sum("reason" in sql for sql, _ in observed) == 1


@pytest.mark.asyncio
async def test_known_run_admission_reasons_refuse_incomplete(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        (item,) = await select_runs(seed, ns, 1)
        key = item.run_id
        await insert_reason(seed, key, "valid", reason_for(ns, item, 4, "[{\\" * 80))
        row = await insert_reason(seed, key, "unproved", None)
        other = await seed.namespace("other")
        (foreign,) = await select_runs(seed, other, 1)
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as old:
            ordinary = await read_known_run_usage(reader, ns, key, budget)
            catalogue = await read_graph_run_observations(reader, ns, [item], budget)
        assert ordinary is not None
        assert ordinary.observation.waits.admission_reasons is None
        assert catalogue[key].admission_waits == 2
        assert all("reason" not in sql for sql, _ in old)
    good = reason_for(ns, item, 0)
    sample = reason_for(ns, item, 5)
    invalid: list[JsonObject | None] = [
        None,
        {},
        {**good, "version": 2},
        {**good, "version": True},
        {**good, "kind": "private"},
        {**good, "observed_at": "private"},
        {**good, "extra": None},
        {**good, "used": 1},
        {**good, "limit": 1.5},
        {**good, "limit": False},
        {**good, "used": 9223372036854775808},
        {**good, "limit": 9223372036854775807, "used": 9223372036854775806},
        {
            **good,
            "scope": {"kind": "execution_recovery", "id": None},
            "limit_name": None,
        },
        {**good, "limit_name": "max_concurrent"},
        {**good, "scope": {"kind": "global", "id": "private"}},
        reason_for(other, foreign, 1),
        reason_for(other, foreign, 2),
        {**sample, "blockers": {"count": 1, "ids": [], "truncated": False}},
        {**sample, "blockers": {"count": 2, "ids": [key, key], "truncated": False}},
        {**sample, "blockers": {"count": 1, "ids": [key], "truncated": True}},
        {**sample, "blockers": {"count": 1, "ids": [42], "truncated": False}},
        {**good, "private": "secret" * 8192},
    ]
    for value in invalid:
        async with database.transaction() as writer:
            await writer.execute(
                update(wait).where(wait.c.id == row).values(reason=value)
            )
        async with snapshot(database) as (reader, budget):
            with pytest.raises(
                PhysicalWorkRejected, match="^invalid physical work source$"
            ) as refusal:
                await inspect_reasons(reader, ns, key, budget)
            assert refusal.value.__cause__ is refusal.value.__context__ is None
    async with database.transaction() as writer:
        await writer.execute(update(wait).where(wait.c.id == row).values(reason=good))
    async with snapshot(database) as (reader, budget):
        counts = (
            await inspect_reasons(reader, ns, key, budget)
        ).waits.admission_reasons
        assert counts == EMPTY | {GLOBAL: 1, "runtime.max_concurrent": 1}
    async with database.transaction() as writer:
        seed = Seeder(writer)
        node = await writer.scalar(
            select(wait.c.node_instance_id).where(wait.c.id == row)
        )
        await writer.execute(
            insert(wait).values(
                id=seed.new_id(),
                node_instance_id=node,
                kind="timer",
                status="open",
                **seed.stamps(),
            )
        )
    async with snapshot(database) as (reader, budget):
        with pytest.raises(PhysicalWorkRejected):
            await inspect_reasons(reader, ns, key, budget)
