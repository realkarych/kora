import pytest
from sqlalchemy import insert, select, update

from kora.db.attempt_capacity import GraphCapSource, read_graph_cap_source
from kora.db.connection import Database, Dialect
from kora.db.graph_catalog import GraphEntry, InvalidGraphEntry, read_graph_entries
from kora.db.graph_defaults import save_graph_default
from kora.db.graph_deployment_reads import StoredGraphVersion
from kora.db.tables import graph_version
from tests.db.seed import Seeder
from tests.db.test_expiry_query_work import query_plan
from tests.db.test_graph_read_admission import executed_queries, insert_admission


@pytest.mark.asyncio
async def test_graph_choices_follow_the_default_within_namespace(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        other = await seed.namespace("other")
        foreign = await seed.graph(other, "report")
        await seed.graph_version(foreign, 9)
        report = await seed.graph(ns, "report")
        selected = await seed.graph_version(report, 2, value_encoding_version=1)
        await insert_admission(writer, selected)
        await seed.graph_version(report, 1)
        retired = await seed.graph_version(report, 3)
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == retired)
            .values(status="retired")
        )
        earlier = await seed.graph(ns, "empty")
        await save_graph_default(writer, report, 2, seed.stamps()["updated_at"])

    async with database.transaction() as reader:
        first = await read_graph_entries(reader, ns, limit=1)
        second = await read_graph_entries(reader, ns, after="empty", limit=1)
        last = await read_graph_entries(reader, ns, after="report", limit=1)
        exact = await read_graph_entries(reader, ns, name="report", limit=1)
        absent = await read_graph_entries(reader, other, name="empty", limit=1)

    assert first == (GraphEntry("empty", earlier, None),)
    assert (
        second
        == exact
        == (GraphEntry("report", report, StoredGraphVersion(selected, 2)),)
    )
    assert not last
    assert not absent
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_graph_choice_refuses_malformed_active_version(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph_id = await seed.graph(ns)
        await seed.graph_version(graph_id)
        await seed.graph_version(graph_id, 2, version_id="bad")

    with pytest.raises(InvalidGraphEntry):
        async with database.transaction() as reader:
            await read_graph_entries(reader, ns, limit=1)

    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_graph_choices_seek_active_index_past_retired_documents(
    database: Database,
) -> None:
    postgres = database.dialect is Dialect.POSTGRESQL
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph_id = await seed.graph(ns)
        active = await seed.graph_version(graph_id, value_encoding_version=1)
        await insert_admission(writer, active)
        with await writer.execute(select(graph_version)) as result:
            fields = dict(result.mappings().one())
        await writer.execute(
            insert(graph_version),
            [
                {
                    **fields,
                    "id": seed.new_id(),
                    "number": number,
                    "status": "retired",
                    "ir": {"old": "x" * 4096},
                }
                for number in range(2, 1002)
            ],
        )
        await save_graph_default(writer, graph_id, 1, seed.stamps()["updated_at"])
        await writer.exec_driver_sql("ANALYZE graph_version")
        if postgres:
            await writer.exec_driver_sql(
                "SET LOCAL plan_cache_mode = force_generic_plan"
            )

        with executed_queries(writer) as queries:
            entries = await read_graph_entries(writer, ns, limit=101)
        plans = [await query_plan(writer, postgres, query) for query in queries]

    assert entries == (GraphEntry("pipeline", graph_id, StoredGraphVersion(active, 1)),)
    assert len(queries) == 1
    plan = " ".join(plans[0])
    if postgres:
        assert "ix_graph_version_active_caps" in plan
    else:
        assert (
            "SEARCH graph_version USING INDEX sqlite_autoindex_graph_version_2 "
            "(graph_id=? AND number=?)"
        ) in plan
        assert "SEARCH graph_default USING INDEX" in plan
        assert "SCAN graph_version" not in plan
    assert "graph_version.ir" not in queries[0][0]
    assert "execution_contract" not in queries[0][0]
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_active_version_without_admission_cannot_fall_back(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph_id = await seed.graph(ns)
        previous = await seed.graph_version(graph_id, value_encoding_version=1)
        await insert_admission(writer, previous)
        await seed.graph_version(graph_id, 2, value_encoding_version=1)

    async with database.transaction() as reader:
        entries = await read_graph_entries(reader, ns, limit=1)

    assert entries == (GraphEntry("pipeline", graph_id, None),)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_unpinned_choices_seek_past_an_unbounded_trial_tail(
    database: Database,
) -> None:
    postgres = database.dialect is Dialect.POSTGRESQL
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph_id = await seed.graph(ns)
        active = await seed.graph_version(graph_id, value_encoding_version=1)
        await insert_admission(writer, active)
        fields = dict((await writer.execute(select(graph_version))).mappings().one())
        await writer.execute(
            insert(graph_version),
            [
                fields | {"id": seed.new_id(), "number": number, "status": "trial"}
                for number in range(2, 1002)
            ],
        )
        await writer.exec_driver_sql("ANALYZE graph_version")
        if postgres:
            await writer.exec_driver_sql(
                "SET LOCAL plan_cache_mode = force_generic_plan"
            )

        with executed_queries(writer) as catalog:
            entries = await read_graph_entries(writer, ns, limit=101)
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == active)
            .values(status="retired")
        )
        with executed_queries(writer) as capacity:
            source = await read_graph_cap_source(writer, graph_id)
        retired = await read_graph_entries(writer, ns, limit=101)
        plans = [
            " ".join(await query_plan(writer, postgres, query))
            for query in (catalog[0], capacity[-1])
        ]

    assert entries == (GraphEntry("pipeline", graph_id, StoredGraphVersion(active, 1)),)
    assert retired == (GraphEntry("pipeline", graph_id, None),)
    assert source == GraphCapSource(active, 1)
    for plan in plans:
        assert "ix_graph_version_released" in plan
