import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Generic, Literal, TypeVar

import httpx
import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    Dialect,
)
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import PhysicalWorkRejected, read_graph_physical_work
from kora.db.graph_run_observation import (
    GraphRunObservation,
    read_graph_run_observations,
)
from kora.db.migrations import upgrade_database
from kora.db.tables import event, graph_version, node_instance, run, wait
from kora.models.graphs import DeployResponse
from kora.scheduler.loop import first_claim_scheduler
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import GRAPH, preparer
from tests.api.first_claim_deadline_support import refuse_claim
from tests.api.scheduler_claim_support import scheduler_claim_ir, scheduler_claim_setup
from tests.api.support import api_capture
from tests.client.support import running_app
from tests.db.seed import Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.engine.graph_output_cases import child
from tests.engine.test_http_trigger_admission import VERSIONS
from tests.scheduler.test_first_claim_scheduler import BOUND, held_sql, stop_on_sql
from tests.scheduler.test_scheduler_admission_sources import deploy_and_trigger
from tests.support.databases import encoded_sqlite_settings

__all__ = ["api_capture", "preparer"]


def counts(**states: int) -> dict[str, int]:
    return {
        "pending": 0,
        "ready": 0,
        "queued": 0,
        "running": 0,
        "waiting": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped": 0,
        "upstream_failed": 0,
        "cancelled": 0,
    } | states


async def observe_runs(
    database: Database, namespace: str, *selected: RunningRun
) -> dict[str, GraphRunObservation]:
    async with snapshot(database) as (connection, budget):
        return await read_graph_run_observations(
            connection, namespace, selected, budget
        )


Observation = TypeVar("Observation")


@dataclass(frozen=True)
class AdmissionHistory(Generic[Observation]):
    namespace: str
    run: RunningRun
    number: int
    promoted: Observation
    waiting: Observation
    before: Observation
    held: Observation
    queued: Observation


AdmissionStep = Literal[
    "opened", "before", "refused", "recovered", "insert", "joined", "held"
]


@dataclass(slots=True)
class AdmissionProgress:
    last: AdmissionStep | None = None
    remaining: float | None = None
    insert_seen: bool = False

    def record(self, step: AdmissionStep, budget: Allowance) -> None:
        self.remaining = budget.deadline - asyncio.get_running_loop().time()
        self.last = step
        if step == "insert":
            self.insert_seen = True

    def note(self) -> str:
        left = "unknown" if self.remaining is None else f"{self.remaining * 1000:+.0f}"
        if len(left) > 7:
            left = "unknown"
        return (
            f"admission last={self.last or 'none'} remaining_ms={left} "
            f"insert_seen={int(self.insert_seen)}"
        )


@contextmanager
def admission_progress() -> Generator[AdmissionProgress]:
    progress = AdmissionProgress()
    try:
        yield progress
    except DatabaseSnapshotRejected as error:
        if error.reason is DatabaseSnapshotFailure.DEADLINE:
            error.add_note(progress.note())
        raise


@pytest.mark.asyncio
async def test_admission_deadline_before_snapshot_has_no_budget(
    database: Database,
) -> None:
    expired = asyncio.get_running_loop().time()

    with pytest.raises(DatabaseSnapshotRejected) as caught, admission_progress():
        async with database.read_snapshot(deadline=expired):
            pytest.fail("Expired snapshot entered")
    async with snapshot(database) as (reader, _):
        result = await reader.scalar(select(1))

    assert caught.value.reason is DatabaseSnapshotFailure.DEADLINE
    assert caught.value.__notes__ == [
        "admission last=none remaining_ms=unknown insert_seen=0"
    ]
    assert result == 1


@pytest.mark.asyncio
async def test_admission_deadline_preserves_the_last_completed_step() -> None:
    budget = Allowance(100_000, asyncio.get_running_loop().time() + 5.0)

    def fail_after(error: BaseException, *steps: AdmissionStep) -> None:
        with admission_progress() as progress:
            for step in steps:
                progress.record(step, budget)
            raise error

    steps: tuple[AdmissionStep, ...] = ("recovered", "insert", "joined", "held")
    for index, last in enumerate(steps, start=1):
        original = DatabaseSnapshotRejected(DatabaseSnapshotFailure.DEADLINE)
        with pytest.raises(DatabaseSnapshotRejected) as caught:
            fail_after(original, *steps[:index])

        assert caught.value is original
        [note] = original.__notes__
        assert note.startswith(f"admission last={last} remaining_ms=")
        assert note.endswith(
            " insert_seen=0" if last == "recovered" else " insert_seen=1"
        )
        assert "unknown" not in note
        assert len(note.encode("ascii")) <= 64

    for other in (
        DatabaseSnapshotRejected(DatabaseSnapshotFailure.UNAVAILABLE),
        asyncio.CancelledError(),
        TimeoutError(),
    ):
        with pytest.raises(type(other)) as propagated:
            fail_after(other, "before")

        assert propagated.value is other
        assert not hasattr(other, "__notes__")


async def follow_admission(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    observe: Callable[
        [AsyncConnection, str, RunningRun, Allowance], Awaitable[Observation]
    ],
) -> AdmissionHistory[Observation]:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    admission = replace(setup.processor, initial_root_only=True)
    namespace = setup.user.principal.namespaces[0].namespace_id
    headers = {"Authorization": str(setup.user.request.authorization)}
    ir = scheduler_claim_ir()
    cutoff = datetime.max.replace(tzinfo=UTC)
    millis = (cutoff - setup.clock.now()) // timedelta(milliseconds=1) - 1000
    child(ir, "graph", "nodes", "agent")["limits"] = {"timeout": f"{millis}ms"}
    del child(ir, "runtime")["limits"]

    async with (
        running_app(setup.app) as origin,
        httpx.AsyncClient(
            base_url=origin, headers=headers, trust_env=False, timeout=BOUND
        ) as api,
        KoraClient(origin, BEARER) as worker,
    ):
        registration = await worker.register_worker(setup.registration)
        await deploy_and_trigger(api, ir, "observed-first")
        first = first_claim_scheduler(admission, page_size=1)
        await first.recover()
        await stop_on_sql(
            first,
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO attempt "),
        )
        deployed, later = await deploy_and_trigger(
            api, scheduler_claim_ir(), "observed-next"
        )
        run_id = later.run_id.removeprefix("run_")
        assert later.graph_version_id == deployed.graph_version_id
        async with database.read_transaction() as reader:
            graph_id = await reader.scalar(
                select(run.c.graph_id).where(run.c.id == run_id)
            )
        assert isinstance(graph_id, str)
        selected = RunningRun(
            graph_id, run_id, later.graph_version_id.removeprefix("gv_")
        )
        await stop_on_sql(
            first_claim_scheduler(admission, page_size=1),
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO node_instance "),
        )

        async def current() -> Observation:
            async with snapshot(database) as (connection, allowance):
                return await observe(connection, namespace, selected, allowance)

        promoted = await current()
        await stop_on_sql(
            first_claim_scheduler(admission, page_size=1),
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO wait "),
        )
        waiting = await current()
        newer = scheduler_claim_ir()
        child(newer, "graph")["description"] = "A later deployment"
        response = await api.post(
            VERSIONS, json={"graph": GRAPH, "ir": newer, "resources": []}
        )
        assert response.status_code == 201
        published = DeployResponse.model_validate(response.json())
        assert published.number > deployed.number
        assert published.graph_version_id != later.graph_version_id
        assert await current() == waiting

        def discharge(sql: str, _: object) -> bool:
            return sql.startswith("UPDATE attempt SET") and "finished_at=" in sql

        with admission_progress() as progress:
            async with AsyncExitStack() as snapshots:
                setup.clock.advance(2)
                async with held_sql(database.writer_engine, discharge) as gates:
                    reached, release = gates
                    claim = asyncio.create_task(
                        refuse_claim(worker, registration.worker_id, setup.request)
                    )
                    try:
                        await asyncio.wait_for(reached.wait(), BOUND)
                        reader, budget = await snapshots.enter_async_context(
                            snapshot(database)
                        )
                        progress.record("opened", budget)
                        before = await observe(reader, namespace, selected, budget)
                        progress.record("before", budget)
                        assert not claim.done()
                    finally:
                        release.set()
                        await claim
                progress.record("refused", budget)
                restarted = first_claim_scheduler(admission)
                await restarted.recover()
                progress.record("recovered", budget)

                def attempt_insert(sql: str, _: object) -> bool:
                    if not sql.startswith("INSERT INTO attempt "):
                        return False
                    progress.record("insert", budget)
                    return True

                await stop_on_sql(restarted, database.writer_engine, attempt_insert)
                progress.record("joined", budget)
                held = await observe(reader, namespace, selected, budget)
                progress.record("held", budget)
        queued = await current()
        async with database.read_transaction() as reader:
            assert await reader.scalar(select(wait.c.status)) == "satisfied"
            assert (
                await reader.scalar(
                    select(event.c.id).where(
                        event.c.run_id == run_id, event.c.kind == "node.waiting"
                    )
                )
                is not None
            )

    return AdmissionHistory(
        namespace, selected, deployed.number, promoted, waiting, before, held, queued
    )


@pytest.mark.asyncio
async def test_graph_run_observation_preserves_pin_through_admission(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async def observe(
        reader: AsyncConnection, namespace: str, selected: RunningRun, budget: Allowance
    ) -> dict[str, GraphRunObservation]:
        return await read_graph_run_observations(reader, namespace, [selected], budget)

    history = await follow_admission(database, preparer, api_capture, observe)

    records = api_capture.finish()
    recovery = max(
        index
        for index, record in enumerate(records)
        if record["event"] == "scheduler.lifecycle"
        and record.get("outcome") == "recovered"
    )
    admission = [
        (record["event"], record.get("outcome", record.get("count")))
        for record in records[recovery + 1 :]
        if record["event"]
        in {
            "engine.admission_discovery.selected",
            "engine.admission_processing.completed",
        }
    ]
    assert admission == [
        ("engine.admission_discovery.selected", 3),
        ("engine.admission_processing.completed", "refused"),
        ("engine.admission_processing.completed", "queued"),
    ]
    selected = history.run
    run_id = selected.run_id
    assert history.promoted == {
        run_id: GraphRunObservation(
            selected, history.number, counts(pending=3), 0, False
        )
    }
    assert (
        history.waiting
        == history.before
        == history.held
        == {
            run_id: GraphRunObservation(
                selected, history.number, counts(waiting=1, pending=2), 1, False
            )
        }
    )
    assert history.queued == {
        run_id: GraphRunObservation(
            selected, history.number, counts(queued=1, pending=2), 0, True
        )
    }


def wait_values(
    seed: Seeder, node: str, kind: str = "admission", status: str = "open"
) -> dict[str, object]:
    return {
        "id": seed.new_id(),
        "node_instance_id": node,
        "kind": kind,
        "status": status,
        **seed.stamps(),
    }


@pytest.mark.asyncio
async def test_graph_run_observation_checks_node_and_wait_scope(
    database: Database,
) -> None:
    maximum = 2**63 - 1 if database.dialect is Dialect.SQLITE else 2**31 - 1
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        current, shared = await select_runs(seed, namespace, 2)
        foreign = await seed.namespace("foreign")
        (other,) = await select_runs(seed, foreign, 1)
        later = await seed.graph_version(current.graph_id, maximum)
        newer = RunningRun(
            current.graph_id, await seed.run(namespace, current.graph_id, later), later
        )
        for state in counts():
            node = await seed.node(current.run_id, state, state)
            if state == "waiting":
                await writer.execute(
                    insert(wait).values(**wait_values(seed, node, "timer"))
                )
        body = await seed.node(current.run_id, "body", "waiting", False)
        historical = await seed.attempt(body, "created")
        unrelated = await seed.node(other.run_id, "unrelated", "waiting")
        waiting = await seed.node(newer.run_id, "root", "waiting")
        expired = await seed.node(newer.run_id, "cancelled_wait", "waiting")
        await writer.execute(
            insert(wait),
            [
                wait_values(seed, body),
                wait_values(seed, unrelated),
                wait_values(seed, waiting, status="satisfied"),
                wait_values(seed, expired, status="cancelled"),
            ],
        )
        active = wait_values(seed, waiting)
        await writer.execute(insert(wait).values(**active))
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == current.version_id)
            .values(status="retired")
        )
    selected = (newer, shared, current)
    expected = {
        current.run_id: GraphRunObservation(
            current, 1, dict.fromkeys(counts(), 1), 0, True
        ),
        shared.run_id: GraphRunObservation(shared, 1, counts(), 0, False),
        newer.run_id: GraphRunObservation(newer, maximum, counts(waiting=2), 1, False),
    }
    assert await observe_runs(database, namespace, *selected) == expected
    async with snapshot(database) as (reader, budget):
        assert await read_graph_run_observations(reader, namespace, [], budget) == {}
        with executed_queries(reader) as captured:
            for bad in (
                other,
                current._replace(version_id=later),
                current._replace(graph_id=other.graph_id),
            ):
                with pytest.raises(PhysicalWorkRejected):
                    await read_graph_run_observations(
                        reader, namespace, [shared, bad], budget
                    )
        assert not any("node_instance" in sql for sql, _ in captured)
        with executed_queries(reader) as physical:
            assert await read_graph_physical_work(
                reader, namespace, selected, budget
            ) == {key: item.physical_work for key, item in expected.items()}
        assert not any(
            "FROM wait" in sql or "FROM main.wait" in sql for sql, _ in physical
        )

    change_wait = update(wait).where(wait.c.id == active["id"])
    change_node = update(node_instance).where(node_instance.c.id == waiting)
    change_version = update(graph_version).where(graph_version.c.id == later)
    for change, restore in (
        (
            change_wait.values(attempt_id=historical),
            change_wait.values(attempt_id=None),
        ),
        (change_wait.values(kind="private_kind"), change_wait.values(kind="admission")),
        (
            change_wait.values(id="private_id"),
            update(wait).where(wait.c.id == "private_id").values(id=active["id"]),
        ),
        (
            change_node.values(status="private_state"),
            change_node.values(status="waiting"),
        ),
        (change_version.values(number=0), change_version.values(number=maximum)),
    ):
        async with database.transaction() as writer:
            await writer.execute(change)
        with pytest.raises(
            PhysicalWorkRejected, match="^invalid physical work source$"
        ):
            await observe_runs(database, namespace, *selected)
        async with database.transaction() as writer:
            await writer.execute(restore)
    assert await observe_runs(database, namespace, *selected) == expected
    async with database.transaction() as writer:
        await writer.execute(
            insert(wait).values(**wait_values(Seeder(writer), waiting, "timer"))
        )
    async with snapshot(database) as (reader, budget):
        with pytest.raises(PhysicalWorkRejected):
            await read_graph_run_observations(reader, namespace, [newer], budget)
        assert budget.remaining == 100_000 - (3 + 2 + 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_graph_run_observation_guards_sqlite_scalars(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "scalars.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            (current,) = await select_runs(seed, namespace, 1)
            node = await seed.node(current.run_id, "node", "waiting")
            await writer.execute(insert(wait).values(**wait_values(seed, node)))
        assert await observe_runs(database, namespace, current) == {
            current.run_id: GraphRunObservation(current, 1, counts(waiting=1), 1, False)
        }
        for change, restore in (
            (
                "UPDATE graph_version SET number=zeroblob(262144)",
                "UPDATE graph_version SET number=1",
            ),
            (
                "UPDATE node_instance SET status=CAST(zeroblob(262144) AS TEXT)",
                "UPDATE node_instance SET status='waiting'",
            ),
            (
                "UPDATE wait SET kind=zeroblob(262144)",
                "UPDATE wait SET kind='admission'",
            ),
            (
                "UPDATE node_instance SET top_level=3",
                "UPDATE node_instance SET top_level=1",
            ),
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
                try:
                    await writer.exec_driver_sql(change)
                finally:
                    await writer.exec_driver_sql("PRAGMA ignore_check_constraints=OFF")
            with pytest.raises(
                PhysicalWorkRejected, match="^invalid physical work source$"
            ):
                await observe_runs(database, namespace, current)
            async with database.transaction() as writer:
                await writer.exec_driver_sql(restore)
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", [False, True])
async def test_graph_run_reader_keeps_checked_selection(
    database: Database, observation: bool
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (checked,) = await select_runs(seed, namespace, 1)
        (foreign,) = await select_runs(seed, await seed.namespace("foreign"), 1)
        await seed.attempt(await seed.node(foreign.run_id, "body"))
    selection = [checked]
    replacement = (
        checked._replace(version_id=foreign.version_id) if observation else foreign
    )

    def reuse_selection(
        connection: object, cursor: object, sql: str, *args: object
    ) -> None:
        if "graph_version AS v" in sql:
            selection[0] = replacement

    async with snapshot(database) as (reader, budget):
        sql_event.listen(
            reader.sync_connection, "after_cursor_execute", reuse_selection
        )
        try:
            read = (
                read_graph_run_observations if observation else read_graph_physical_work
            )
            actual = await read(reader, namespace, selection, budget)
        finally:
            sql_event.remove(
                reader.sync_connection, "after_cursor_execute", reuse_selection
            )

    assert selection == [replacement]
    assert budget.remaining == 100_000 - 3
    if observation:
        assert actual == {
            checked.run_id: GraphRunObservation(checked, 1, counts(), 0, False)
        }
    else:
        assert actual == {checked.run_id: False}
