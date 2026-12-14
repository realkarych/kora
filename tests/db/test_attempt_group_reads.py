import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

import httpx
import pytest
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.util import await_

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.attempt_group_queries import read_ranges
from kora.db.attempt_group_reads import (
    AttemptGroupObservation,
    AttemptInterval,
    RetainedAttempt,
    VerifiedAttemptGroup,
    attempt_group_snapshot,
    read_attempt_group,
)
from kora.db.connection import Database, Dialect
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.tables import attempt, node_instance, run
from kora.scheduler.loop import first_claim_scheduler
from tests.api.deployment_cases import preparer
from tests.api.scheduler_claim_support import scheduler_claim_ir, scheduler_claim_setup
from tests.api.support import api_capture
from tests.client.support import running_app
from tests.db.closing import CONDITION_DEADLINE_SECONDS
from tests.db.seed import Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs
from tests.db.test_graph_read_admission import executed_queries
from tests.scheduler.test_first_claim_scheduler import BOUND, stop_on_sql
from tests.scheduler.test_scheduler_admission_sources import deploy_and_trigger

__all__ = ["api_capture", "preparer"]


@dataclass(frozen=True, slots=True)
class Group:
    namespace: str
    run_id: str
    nodes: tuple[str, ...]

    @property
    def parent_rows(self) -> int:
        return 1 + len(set(self.nodes))


def allowance(rows: int = 100_000, seconds: float = 5.0) -> Allowance:
    return Allowance(rows, asyncio.get_running_loop().time() + seconds)


@asynccontextmanager
async def borrowed(
    database: Database, group: Group, budget: Allowance | None = None
) -> AsyncGenerator[VerifiedAttemptGroup]:
    budget = budget or allowance()
    async with attempt_group_snapshot(database, budget) as snapshot:
        reader = snapshot.connection
        if budget.remaining < group.parent_rows:
            raise PhysicalWorkLimit()
        with await reader.execute(
            select(run.c.id).where(
                run.c.id == group.run_id, run.c.namespace_id == group.namespace
            )
        ) as owner:
            if owner.scalar_one_or_none() != group.run_id:
                raise PhysicalWorkRejected()
            budget.remaining -= 1
        with await reader.execute(
            select(node_instance.c.id).where(
                node_instance.c.run_id == group.run_id,
                node_instance.c.id.in_(group.nodes),
            )
        ) as result:
            nodes = set(result.scalars())
            budget.remaining -= len(nodes)
            if nodes != set(group.nodes):
                raise PhysicalWorkRejected()
        yield VerifiedAttemptGroup(snapshot, group.nodes)


async def populate_group(
    database: Database, width: int = 1, count: int = 0, stride: int = 2
) -> Group:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        key = await seed.run(namespace, graph, version, status="cancelled")
        nodes = await seed.nodes(
            key, [f"prior[{i}]" for i in range(width)], "cancelled", False
        )
        group = Group(namespace, key, tuple(nodes))
        if not count:
            return group
        initial = await seed.attempt(nodes[0], "cancelled")
        with await writer.execute(
            select(attempt).where(attempt.c.id == initial)
        ) as saved:
            template = dict(saved.mappings().one())
        for start in range(1, count, 400):
            rows = [
                template
                | {
                    "id": seed.new_id(),
                    "node_instance_id": nodes[i % width],
                    "number": 1 + i // width,
                    "recovery_required": i % stride == 1,
                }
                for i in range(start, min(start + 400, count))
            ]
            (await writer.execute(insert(attempt), rows[::-1])).close()
        return group


async def members(database: Database, group: Group) -> list[RetainedAttempt]:
    async with database.read_transaction() as reader:
        with await reader.execute(
            select(
                attempt.c.id, attempt.c.node_instance_id, attempt.c.recovery_required
            )
            .where(attempt.c.node_instance_id.in_(group.nodes))
            .order_by(attempt.c.id)
        ) as rows:
            return [RetainedAttempt(key, node, flag) for key, node, flag in rows]


def expected(
    rows: Sequence[RetainedAttempt],
    limit: int = 100,
    recovery: bool | None = None,
    interval: AttemptInterval | None = None,
) -> AttemptGroupObservation:
    matches = [
        item
        for item in rows
        if (recovery is None or recovery == item.recovery_required)
        and (interval is None or interval.after < item.attempt_id <= interval.ceiling)
    ]
    ceiling = rows[-1].attempt_id if rows else None
    return AttemptGroupObservation(
        interval.ceiling if interval else ceiling,
        tuple(matches[:limit]),
        matches[limit].attempt_id if len(matches) > limit else None,
    )


@pytest.mark.asyncio
async def test_attempt_group_reads_retained_members(database: Database) -> None:
    group = await populate_group(database, 3)
    for empty in (group, replace(group, nodes=())):
        assert await read_attempt_group(borrowed(database, empty)) == expected([])
    async with database.transaction() as writer:
        seed = Seeder(writer)
        excluded: list[str] = []
        for namespace in (group.namespace, await seed.namespace("foreign")):
            other = (await select_runs(seed, namespace, 1))[0]
            outside = await seed.node(other.run_id, "other")
            excluded.append(outside)
            await seed.attempt(outside)
        for number in (2, 1):
            for index, node in enumerate(reversed(group.nodes)):
                key = await seed.attempt(node, "cancelled", number)
                if number == 2:
                    await writer.execute(
                        update(node_instance)
                        .where(node_instance.c.id == node)
                        .values(current_attempt_id=key, attempt_count=2)
                    )
                if index == 0 or (index == 1 and number == 1):
                    await writer.execute(
                        update(attempt)
                        .where(attempt.c.id == key)
                        .values(recovery_required=True)
                    )
    saved = await members(database, group)
    assert len(saved) == 6
    for chosen in (group, *(replace(group, nodes=(node,)) for node in group.nodes)):
        scoped = [row for row in saved if row.node_id in chosen.nodes]
        for flag in (None, False, True):
            answer = await read_attempt_group(
                borrowed(database, chosen), recovery_required=flag
            )
            assert answer == expected(scoped, recovery=flag)
            assert saved[-1].attempt_id not in repr(answer)
    for outsider in excluded:
        with pytest.raises(PhysicalWorkRejected):
            await read_attempt_group(
                borrowed(database, replace(group, nodes=(*group.nodes, outsider)))
            )
    with pytest.raises(PhysicalWorkRejected):
        await read_attempt_group(
            borrowed(database, replace(group, namespace=namespace))
        )


@pytest.mark.asyncio
async def test_attempt_group_reads_scheduler_admission(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    headers = {"Authorization": str(setup.user.request.authorization)}
    async with (
        running_app(setup.app) as origin,
        httpx.AsyncClient(
            base_url=origin, headers=headers, trust_env=False, timeout=BOUND
        ) as api,
    ):
        _, triggered = await deploy_and_trigger(
            api, scheduler_claim_ir(), "attempt-group"
        )
        scheduler = first_claim_scheduler(
            replace(setup.processor, initial_root_only=True), page_size=1
        )
        await scheduler.recover()
        await stop_on_sql(
            scheduler,
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO attempt "),
        )
        key = triggered.run_id.removeprefix("run_")
        async with database.read_transaction() as reader:
            with await reader.execute(
                select(node_instance.c.id, node_instance.c.status)
                .where(node_instance.c.run_id == key)
                .limit(4)
            ) as result:
                states = {str(node): state for node, state in result}
            assert sorted(states.values()) == ["pending", "pending", "queued"]
        group = Group(
            setup.user.principal.namespaces[0].namespace_id, key, tuple(states)
        )
        saved = await members(database, group)
        assert len(saved) == 1
        assert await read_attempt_group(borrowed(database, group)) == expected(saved)


@pytest.mark.asyncio
async def test_attempt_group_continues_in_one_snapshot(database: Database) -> None:
    group = await populate_group(database, 3, 613)
    before = await members(database, group)
    previous = before[90].attempt_id
    changed = False

    async def commit() -> None:
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == previous)
                .values(recovery_required=True)
            )
            await Seeder(writer).attempt(group.nodes[0], "cancelled", 999)

    def between_batches(
        connection: object, cursor: object, sql: str, *args: object
    ) -> None:
        nonlocal changed
        if "attempt_key" in sql and not changed:
            changed = True
            await_(asyncio.wait_for(commit(), CONDITION_DEADLINE_SECONDS))

    @asynccontextmanager
    async def concurrent() -> AsyncGenerator[VerifiedAttemptGroup]:
        async with borrowed(database, group) as source:
            sync = source.connection.sync_connection
            event.listen(sync, "after_cursor_execute", between_batches)
            try:
                yield source
            finally:
                event.remove(sync, "after_cursor_execute", between_batches)

    assert await read_attempt_group(concurrent(), recovery_required=True) == expected(
        before, recovery=True
    )
    after = await members(database, group)
    assert changed
    assert len(after) == len(before) + 1
    assert after[90].recovery_required
    budget = allowance()
    assert await read_attempt_group(borrowed(database, group, budget)) == expected(
        after
    )
    for limit in (1, 50, 100):
        for size in (0, limit, limit + 1):
            interval = AttemptInterval(
                after[400].attempt_id, after[400 + size].attempt_id
            )
            answer = await read_attempt_group(
                borrowed(database, group), limit=limit, interval=interval
            )
            assert answer == expected(after, limit, interval=interval)
    interval = AttemptInterval(before[89].attempt_id, before[90].attempt_id)
    answer = await read_attempt_group(
        borrowed(database, group), interval=interval, recovery_required=True
    )
    assert answer == expected(after, recovery=True, interval=interval)


@pytest.mark.asyncio
async def test_attempt_group_refuses_unqualified_inputs(database: Database) -> None:
    group = await populate_group(database, 101)
    with pytest.raises(PhysicalWorkLimit):
        await read_attempt_group(borrowed(database, group))
    nodes = group.nodes[:2]
    with pytest.raises(PhysicalWorkRejected):
        await read_attempt_group(borrowed(database, replace(group, nodes=nodes * 2)))
    for limit in (0, 101):
        with pytest.raises(PhysicalWorkLimit):
            await read_attempt_group(borrowed(database, group), limit=limit)
    for interval in (
        AttemptInterval(nodes[1], nodes[0]),
        AttemptInterval("", nodes[0]),
    ):
        with pytest.raises(PhysicalWorkRejected):
            await read_attempt_group(borrowed(database, group), interval=interval)


@pytest.mark.asyncio
async def test_attempt_group_rejects_invalid_sources(
    database: Database,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    group = await populate_group(database, count=207)
    saved = await members(database, group)
    bad = "Z" * 26
    final = saved[-2].attempt_id
    assert saved[-2].recovery_required
    sqlite = database.dialect is Dialect.SQLITE
    if sqlite:
        for value, cost in (
            (-1, 1),
            (0.5, 2),
            (2, 3),
            ("invalid-flag", 3),
            (bytes(262144), 3),
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
                try:
                    await writer.exec_driver_sql(
                        "UPDATE attempt SET recovery_required=? WHERE id=?",
                        (value, final),
                    )
                finally:
                    await writer.exec_driver_sql("PRAGMA ignore_check_constraints=OFF")
            budget = allowance()
            with pytest.raises(PhysicalWorkRejected):
                await read_attempt_group(
                    borrowed(database, group, budget),
                    interval=AttemptInterval(saved[0].attempt_id, saved[1].attempt_id),
                    recovery_required=False,
                )
            assert 100_000 - budget.remaining == group.parent_rows + cost
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == final)
                .values(recovery_required=True)
            )
    else:
        with pytest.raises(DBAPIError):
            async with database.transaction() as writer:
                await writer.execute(
                    text("UPDATE attempt SET recovery_required='invalid-flag'")
                )
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt).where(attempt.c.id == final).values(id=bad)
        )
    caplog.clear()
    capsys.readouterr()
    budget = allowance()
    with pytest.raises(
        PhysicalWorkRejected, match="^invalid physical work source$"
    ) as caught:
        await read_attempt_group(
            borrowed(database, group, budget), recovery_required=False, limit=1
        )
    assert 100_000 - budget.remaining == group.parent_rows + 207 + (2 if sqlite else 0)
    assert caught.value.__cause__ is caught.value.__context__ is None
    emitted = str(capsys.readouterr()) + caplog.text + repr(caught.value)
    for secret in (bad, group.nodes[0], saved[0].attempt_id, "SELECT ", "invalid-flag"):
        assert secret not in emitted
    async with database.read_snapshot(deadline=allowance().deadline) as connection:
        with executed_queries(connection) as queries:
            keys = await read_ranges(
                connection, {group.nodes[0]: saved[-4].attempt_id}, True, None, 10
            )
        assert len(queries) == 1
        assert keys == [(group.nodes[0], True, None)]
