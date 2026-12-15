from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Generic, TypeVar

import httpx
import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database, Dialect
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
from tests.scheduler.test_first_claim_scheduler import BOUND, stop_on_sql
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
        async with snapshot(database) as (reader, budget):
            before = await observe(reader, namespace, selected, budget)
            setup.clock.advance(2)
            await refuse_claim(worker, registration.worker_id, setup.request)
            restarted = first_claim_scheduler(admission, page_size=1)
            await restarted.recover()
            await stop_on_sql(
                restarted,
                database.writer_engine,
                lambda sql, _: sql.startswith("INSERT INTO attempt "),
            )
            held = await observe(reader, namespace, selected, budget)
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
