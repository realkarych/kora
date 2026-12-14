import asyncio
import os
import re
import signal
import sqlite3
import sys
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from multiprocessing import get_context
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import delete, insert, literal_column, select, text, update
from sqlalchemy.event import listen, remove
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.serving import sqlite_serving_admit
from kora.db.connection import (
    DATABASE_URL_VARIABLE,
    Database,
    DatabaseSettings,
    Dialect,
    parse_database_url,
)
from kora.db.custody_schema import ISOLATED_FRONTIER_REVISION
from kora.db.migrations import current_revision, upgrade_database
from kora.db.run_event_maintenance_admission import (
    PREDECESSOR_REVISION,
    MaintenanceProfile,
    PositionMaintenanceRefused,
    parse_evidence,
    predecessor_shape,
    protected_open,
)
from kora.db.run_event_position_reads import (
    PositionTransition,
    read_position_transition,
)
from kora.db.run_event_position_v1 import (
    MAX_POSITION,
    POSITION_REVISION,
    RunEventPositionRejected,
)
from kora.db.run_input_parent import INPUT_SENTINEL
from kora.db.tables import (
    event,
    run,
    run_event_position,
    run_event_position_state,
    run_event_position_transition,
    run_inputs,
)
from kora.db.transactions import writer_transaction
from kora.db.types import as_json_value
from kora.engine.locks import TransitionLocks
from kora.engine.run_event_position_maintenance import prepare_run_event_positions
from tests.db.closing import ConnectionLedger, sqlite_companions
from tests.db.run_event_position_cancellation import (
    Verifier,
    cancel_position_preparation,
)
from tests.db.seed import START, Seeder
from tests.db.test_first_claim_catalog_migration import ordinary_catalog_files
from tests.db.test_grant_history_reads import plan_nodes
from tests.db.test_graph_read_admission import executed_queries, sqlite_instructions
from tests.db.test_run_event_reads import SYSTEM, USER, seed_event, seed_run
from tests.engine.lock_support import DeliberateRollback, lock_inventory
from tests.observability.conftest import run_kora
from tests.support.databases import sqlite_settings

OPERATION: str = "2" * 32
PROOF: str = "a" * 64


class PreparationInterrupted(RuntimeError):
    pass


def test_maintenance_evidence_refuses_large_json_integers_with_fixed_error() -> None:
    payload = b'{"control_inode":' + b"7" * 5000 + b"}"
    with pytest.raises(
        RunEventPositionRejected, match=r"^Run-event position state was not admitted\.$"
    ):
        parse_evidence(payload, MaintenanceProfile)


def test_maintenance_open_refuses_nonrepresentable_path_with_fixed_error(
    tmp_path: Path,
) -> None:
    def accept_acl(_: int) -> None:
        raise AssertionError("invalid path reached descriptor admission")

    with ExitStack() as stack, pytest.raises(RunEventPositionRejected):
        protected_open(stack, tmp_path / "invalid\0path", os.getuid(), accept_acl)


@pytest.mark.asyncio
async def test_prepared_catalog_refuses_drift_in_retained_run_schema(
    database: Database,
) -> None:
    settings = database.settings
    assert (await upgrade_database(settings)).steps == 0
    async with database.transaction() as writer:
        (
            await writer.execute(
                text("ALTER TABLE run RENAME COLUMN namespace_id TO wrong_scope")
            )
        ).close()
    await database.close()

    with pytest.raises(RunEventPositionRejected):
        await upgrade_database(settings)
    if settings.dialect is Dialect.SQLITE:
        with pytest.raises(RunEventPositionRejected):
            await asyncio.to_thread(sqlite_serving_admit, settings, None)


@pytest.mark.asyncio
async def test_prepared_positions_require_the_native_claim_catalog(
    database: Database,
) -> None:
    settings = database.settings
    assert (await upgrade_database(settings)).steps == 0
    sqlite = settings.dialect is Dialect.SQLITE
    damage = (
        "DROP TABLE first_claim_renderer_behavior"
        if sqlite
        else "CREATE TABLE first_claim_renderer_behavior (foreign_id integer)"
    )
    async with database.transaction() as writer:
        (await writer.exec_driver_sql(damage)).close()
    await database.close()

    with pytest.raises(RunEventPositionRejected):
        await upgrade_database(settings)
    if sqlite:
        with pytest.raises(RunEventPositionRejected):
            await asyncio.to_thread(sqlite_serving_admit, settings, None)


@pytest.mark.asyncio
async def test_prepared_catalog_refuses_missing_retained_run_input_lookup(
    database: Database,
) -> None:
    settings = database.settings
    assert (await upgrade_database(settings)).steps == 0
    sqlite = settings.dialect is Dialect.SQLITE
    lookup = (
        text(
            "SELECT EXISTS (SELECT 1 FROM main.sqlite_schema "
            "WHERE type = 'index' AND name = 'ix_run_inputs_locator')"
        )
        if sqlite
        else text("SELECT pg_catalog.to_regclass('public.pk_run_inputs') IS NOT NULL")
    )
    damage = (
        "DROP INDEX ix_run_inputs_locator"
        if sqlite
        else "ALTER TABLE run_inputs DROP CONSTRAINT pk_run_inputs"
    )
    projection, params = b'{"name":"retained"}', b'{"count":3,"name":"retained"}'
    async with database.transaction() as writer:
        scope = await seed_run(writer, "retained-inputs")
        (
            await writer.execute(
                update(run)
                .where(run.c.id == scope.run_id)
                .values(
                    input_encoding_version=1,
                    cel_params_projection=INPUT_SENTINEL,
                    params=INPUT_SENTINEL,
                )
            )
        ).close()
        (
            await writer.execute(
                insert(run_inputs).values(
                    run_id=scope.run_id, cel_projection=projection, params=params
                )
            )
        ).close()
        assert await writer.scalar(lookup)
        (await writer.exec_driver_sql(damage)).close()
    await database.close()

    image = settings.sqlite_path.read_bytes() if sqlite else None
    probe = Database(settings)
    ledger = ConnectionLedger(probe)
    statements: list[str] = []

    def capture(_: object, __: object, statement: str, *details: object) -> None:
        statements.append(statement)

    engine = probe.writer_engine.sync_engine
    listen(engine, "before_cursor_execute", capture)
    try:
        with pytest.raises(
            PositionMaintenanceRefused,
            match=r"^Run-event position state was not admitted\.$",
        ):
            await upgrade_database(settings, lambda _: probe)
    finally:
        remove(engine, "before_cursor_execute", capture)
        await probe.close()
    assert ledger.outstanding == 0
    assert ledger.opened == ledger.closed
    assert bool(statements) is not sqlite
    assert all(
        statement.split(maxsplit=1)[0].upper() in {"SELECT", "SET", "SHOW"}
        for statement in statements
    )
    if sqlite:
        assert ledger.checkouts == 0
        with pytest.raises(PositionMaintenanceRefused):
            await asyncio.to_thread(sqlite_serving_admit, settings, None)
        assert settings.sqlite_path.read_bytes() == image
        assert not sqlite_companions(database)

    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == POSITION_REVISION
            assert not await reader.scalar(lookup)
            with await reader.execute(select(run_inputs)) as rows:
                assert tuple(rows.one()) == (scope.run_id, projection, params)
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stamp",
    [
        pytest.param("unrecognized_revision", id="foreign"),
        pytest.param("run_event_position_0035", id="obsolete-positions"),
        pytest.param(ISOLATED_FRONTIER_REVISION, id="isolated"),
        pytest.param("界" * 24, id="oversized"),
    ],
)
async def test_current_revision_bounds_and_refuses_invalid_stamps(
    database: Database, stamp: str
) -> None:
    async with database.transaction() as writer:
        assert await writer.run_sync(current_revision) == POSITION_REVISION
        (
            await writer.execute(
                text("UPDATE alembic_version SET version_num = :stamp"),
                {"stamp": stamp},
            )
        ).close()
    async with database.read_snapshot() as reader:
        with (
            executed_queries(reader) as queries,
            pytest.raises(
                PositionMaintenanceRefused,
                match=r"^Run-event position state was not admitted\.$",
            ),
        ):
            await reader.run_sync(current_revision)
        ((query, params),) = [
            (query, params) for query, params in queries if "version_num" in query
        ]
        assert query.rstrip().endswith("LIMIT 2")
        if len(stamp.encode()) > 64:
            with await reader.exec_driver_sql(query, params) as rows:
                assert rows.scalars().all() == [None]
        assert (
            await reader.scalar(text("SELECT version_num FROM alembic_version"))
            == stamp
        )


@pytest.mark.asyncio
async def test_sqlite_catalog_target_refuses_obsolete_stamp_before_writer(
    tmp_path: Path,
) -> None:
    settings = parse_database_url(f"sqlite+aiosqlite:///{tmp_path / 'catalog.sqlite'}")
    await upgrade_database(settings, target=PREDECESSOR_REVISION)
    source = Database(settings)
    try:
        async with source.transaction() as writer:
            await writer.execute(
                text("UPDATE alembic_version SET version_num = :stamp"),
                {"stamp": "run_event_position_0035"},
            )
    finally:
        await source.close()
    original = settings.sqlite_path.read_bytes()
    probe = Database(settings)
    ledger = ConnectionLedger(probe)
    try:
        with pytest.raises(PositionMaintenanceRefused):
            await upgrade_database(
                settings, lambda _: probe, target=PREDECESSOR_REVISION
            )
        assert ledger.opened == ledger.checkouts == 0
        assert not sqlite_companions(probe)
        assert settings.sqlite_path.read_bytes() == original
    finally:
        await probe.close()


@pytest.mark.asyncio
async def test_predecessor_refuses_colliding_successor_relation(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await upgrade_database(settings, target=PREDECESSOR_REVISION)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            assert await writer.run_sync(predecessor_shape, pristine=True)
            collision = text("CREATE TABLE run_event_position (id integer)")
            (await writer.execute(collision)).close()
            assert not await writer.run_sync(predecessor_shape, pristine=True)
            assert await writer.run_sync(predecessor_shape)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_preparation_normalizes_refusal_before_writer_checkout(
    database: Database,
) -> None:
    async def observe_fence() -> None:
        assert database.units_in_flight() == 0

    await database.close()
    ledger = ConnectionLedger(database)
    with pytest.raises(RunEventPositionRejected):
        await prepare_run_event_positions(database, OPERATION, PROOF, observe_fence)
    assert ledger.opened == ledger.closed == 0


async def mark_frozen_fixture(connection: AsyncConnection) -> None:
    await connection.execute(delete(run_event_position_state))
    await connection.execute(
        update(run_event_position_transition)
        .where(run_event_position_transition.c.id == 1)
        .values(operation=OPERATION, proof=PROOF, ready=False)
    )


async def original_rows(database: Database) -> list[dict[str, object]]:
    async with database.read_snapshot() as reader:
        with await reader.execute(select(event).order_by(event.c.id)) as rows:
            return [dict(row) for row in rows.mappings()]


async def positioned_rows(database: Database, run_id: str) -> list[tuple[int, str]]:
    positions = run_event_position.c
    async with database.read_snapshot() as reader:
        with await reader.execute(
            select(positions.position, positions.event_id)
            .where(positions.run_id == run_id)
            .order_by(positions.position)
        ) as rows:
            return [cast(tuple[int, str], tuple(row)) for row in rows]


async def run_checkpoint(
    database: Database, run_id: str
) -> tuple[int, str | None, bool]:
    state = run_event_position_state.c
    async with database.read_snapshot() as reader:
        with await reader.execute(
            select(state.high_water, state.legacy_event_id, state.ready).where(
                state.run_id == run_id
            )
        ) as rows:
            return cast(tuple[int, str | None, bool], tuple(rows.one()))


@dataclass(frozen=True)
class MaintenanceSeek:
    relation: str
    keys: tuple[tuple[str, str], ...]
    rows: int = 1
    backward: bool = False


async def assert_maintenance_seek(
    writer: AsyncConnection,
    query: str,
    arguments: tuple[object, ...],
    seek: MaintenanceSeek,
) -> None:
    if writer.dialect.name == Dialect.POSTGRESQL:
        with await writer.exec_driver_sql(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + query, arguments
        ) as result:
            nodes = plan_nodes(as_json_value(result.scalar_one()))
        assert all(
            node.get("Node Type") not in ("Sort", "Incremental Sort") for node in nodes
        )
        access, *nested = [node for node in nodes if "Relation Name" in node]
        assert access["Relation Name"] == seek.relation
        assert access["Node Type"] in ("Index Scan", "Index Only Scan")
        condition = str(access["Index Cond"])
        assert all(re.search(rf"\b{column}\b", condition) for column, _ in seek.keys)
        assert access["Actual Loops"] == 1
        assert access["Actual Rows"] == seek.rows
        assert access.get("Rows Removed by Filter", 0) == 0
        if seek.backward:
            assert access["Scan Direction"] == "Backward"
            [event_lookup] = nested
            assert event_lookup["Relation Name"] == "event"
            assert event_lookup["Node Type"] in ("Index Scan", "Index Only Scan")
            assert re.search(r"\bid\b", str(event_lookup["Index Cond"]))
            assert event_lookup["Actual Loops"] == seek.rows
            assert event_lookup["Actual Rows"] == seek.rows
            assert event_lookup.get("Rows Removed by Filter", 0) == 0
        else:
            assert not nested
        return

    with await writer.exec_driver_sql(
        "EXPLAIN QUERY PLAN " + query, arguments
    ) as result:
        entries = [str(row["detail"]) for row in result.mappings()]
    keys = " AND ".join(f"{column}{operator}?" for column, operator in seek.keys)
    assert entries[0].startswith(f"SEARCH {seek.relation} ")
    assert " INDEX " in entries[0]
    assert entries[0].endswith(f"({keys})")
    assert not any(
        "TEMP B-TREE" in entry or entry.startswith("SCAN ") for entry in entries
    )
    if seek.backward:
        assert any(
            entry.startswith("SEARCH event ") and " INDEX " in entry
            for entry in entries
        )
        instructions = await sqlite_instructions(writer, query, arguments)
        assert {"SeekLE", "Prev"} <= {instruction[1] for instruction in instructions}

    with await writer.exec_driver_sql(query, arguments) as result:
        assert len(result.all()) == seek.rows


@pytest.mark.asyncio
async def test_frozen_tail_and_suffix_use_exact_native_index_seeks(
    database: Database,
) -> None:
    postgres = database.dialect is Dialect.POSTGRESQL
    histories = 1025
    identities = [f"{ordinal:026d}" for ordinal in range(1, histories + 1)]
    async with database.transaction() as writer:
        await mark_frozen_fixture(writer)
        seeder = Seeder(writer)
        namespace = await seeder.namespace("completed-history")
        graph_id = await seeder.graph(namespace)
        version_id = await seeder.graph_version(graph_id)
        completed = await seeder.runs(namespace, graph_id, version_id, histories)
        scope = await seed_run(writer, "indexed-history")
        unrelated = await seed_run(writer, "unrelated-history")
        assert completed[-1] < scope.run_id < unrelated.run_id
        await writer.execute(
            update(run_event_position_transition)
            .where(run_event_position_transition.c.id == 1)
            .values(after_run_id=completed[-1])
        )
        for owner, offset in ((scope, 0), (unrelated, histories)):
            await writer.execute(
                insert(event),
                [
                    {
                        "id": f"{ordinal + offset:026d}",
                        "namespace_id": owner.namespace_id,
                        "run_id": owner.run_id,
                        "node_instance_id": owner.node_id,
                        "attempt_id": owner.attempt_id,
                        "kind": "run.succeeded",
                        "actor": SYSTEM,
                        "at": START,
                        "payload": {"private": "p" * 1024},
                        "created_at": START,
                        "updated_at": START,
                    }
                    for ordinal in range(1, histories + 1)
                ],
            )
        for owner, keys in (
            (scope, identities[:-1]),
            (
                unrelated,
                [f"{ordinal + histories:026d}" for ordinal in range(1, histories + 1)],
            ),
        ):
            await writer.execute(
                insert(run_event_position),
                [
                    {"run_id": owner.run_id, "position": ordinal, "event_id": identity}
                    for ordinal, identity in enumerate(keys, start=1)
                ],
            )
            await writer.execute(
                update(run_event_position_state)
                .where(
                    run_event_position_state.c.run_id == owner.run_id,
                )
                .values(
                    high_water=len(keys),
                    legacy_event_id=keys[-1],
                    ready=False,
                )
            )
        for relation in (
            "event",
            "run",
            "run_event_position",
            "run_event_position_state",
        ):
            await writer.exec_driver_sql("ANALYZE " + relation)

    planner_settings = text("""
        SELECT pg_catalog.current_setting('enable_seqscan'),
               pg_catalog.current_setting('enable_bitmapscan'),
               pg_catalog.current_setting('enable_indexscan'),
               pg_catalog.pg_backend_pid()
        """)
    async with database.transaction() as writer:
        planner_before = (
            (await writer.execute(planner_settings)).one() if postgres else None
        )

    async def verify_fence() -> None:
        assert database.writer_is_free()

    batches: list[list[tuple[str, tuple[object, ...]]]] = []
    with ExitStack() as observers:

        async def record_batch(writer: AsyncConnection) -> None:
            batches.append(observers.enter_context(executed_queries(writer)))

        await prepare_run_event_positions(
            database, OPERATION, PROOF, verify_fence, verify_writer=record_batch
        )
    assert await run_checkpoint(database, scope.run_id) == (
        histories,
        identities[-1],
        True,
    )
    assert await run_checkpoint(database, unrelated.run_id) == (
        histories,
        f"{2 * histories:026d}",
        True,
    )
    async with database.read_snapshot() as reader:
        assert await read_position_transition(reader) == PositionTransition(
            OPERATION, PROOF, unrelated.run_id, True
        )

    run_point = MaintenanceSeek("run", (("id", "="),))
    run_cursor = MaintenanceSeek("run", (("id", ">"),))
    checkpoint = MaintenanceSeek("run_event_position_state", (("run_id", "="),))
    tail = MaintenanceSeek("run_event_position", (("run_id", "="),), backward=True)
    suffix = MaintenanceSeek("event", (("run_id", "="), ("id", ">")))
    expected = (
        (
            run_point,
            checkpoint,
            replace(tail, rows=0),
            run_cursor,
            checkpoint,
            tail,
            suffix,
        ),
        (
            run_point,
            checkpoint,
            tail,
            run_cursor,
            checkpoint,
            tail,
            replace(suffix, rows=0),
        ),
        (run_point, checkpoint, tail, replace(run_cursor, rows=0)),
    )
    relations = {seek.relation for batch in expected for seek in batch}

    async with database.transaction() as writer:
        if postgres:
            assert (await writer.execute(planner_settings)).one() == planner_before
        for statements, expected_seeks in zip(batches, expected, strict=True):
            queries = [
                (sequence, query, arguments)
                for sequence, (query, arguments) in enumerate(statements)
                if query.startswith("SELECT")
                and query.rpartition("\nFROM ")[2].split(maxsplit=1)[0] in relations
            ]
            if postgres:
                [setting] = [
                    sequence
                    for sequence, (query, _) in enumerate(statements)
                    if "set_config('enable_seqscan'" in query
                ]
                assert setting < queries[0][0]
                query, arguments = statements[setting]
                await writer.exec_driver_sql(query, arguments)
                planner_during = (await writer.execute(planner_settings)).one()
                assert tuple(planner_during[:3]) == ("off", "off", "on")
            for (_, query, arguments), seek in zip(
                queries, expected_seeks, strict=True
            ):
                await assert_maintenance_seek(writer, query, arguments, seek)


@pytest.mark.asyncio
async def test_frozen_positions_resume_the_committed_prefix_without_relabeling(
    database: Database,
) -> None:
    ids = [f"{number:026d}" for number in range(1, 259)]
    async with database.transaction() as writer:
        first = await seed_run(writer, "frozen-first")
        sibling = await seed_run(writer, "frozen-sibling")
        empty = await seed_run(writer, "frozen-empty")
        sibling_event = await seed_event(writer, sibling, SYSTEM, 8)
        for identity in reversed(ids[1:]):
            await seed_event(writer, first, USER, 8, event_id=identity)
    async with database.transaction() as writer:
        await seed_event(writer, first, SYSTEM, 13, event_id=ids[0])

    async def discard_original() -> None:
        async with database.transaction() as writer:
            await seed_event(writer, first, SYSTEM, 0, event_id="0" * 26)
            raise DeliberateRollback()

    with pytest.raises(DeliberateRollback):
        await discard_original()
    before = await original_rows(database)
    assert len(before) == len(ids) + 1
    assert first.run_id < sibling.run_id < empty.run_id
    async with database.transaction() as writer:
        await mark_frozen_fixture(writer)
    ledger = ConnectionLedger(database)

    async def interrupt_after_first_commit() -> None:
        if await positioned_rows(database, first.run_id):
            raise PreparationInterrupted()

    async def observe_held_fixture() -> None:
        assert ledger.outstanding == database.units_in_flight() == 0
        assert database.writer_is_free()

    async def refuse_current_writer(writer: AsyncConnection) -> None:
        assert writer_transaction(writer).connection is writer
        assert (await read_position_transition(writer)).ready is False
        raise PreparationInterrupted()

    with pytest.raises(PreparationInterrupted):
        await prepare_run_event_positions(
            database,
            OPERATION,
            PROOF,
            observe_held_fixture,
            verify_writer=refuse_current_writer,
        )
    assert await positioned_rows(database, first.run_id) == []
    await observe_held_fixture()

    with pytest.raises(PreparationInterrupted):
        await prepare_run_event_positions(
            database, OPERATION, PROOF, interrupt_after_first_commit
        )
    prefix = await positioned_rows(database, first.run_id)
    checkpoint = await run_checkpoint(database, first.run_id)
    async with database.read_snapshot() as reader:
        interrupted = await read_position_transition(reader)
    await observe_held_fixture()
    assert await lock_inventory(database) == []
    settings = database.settings
    await database.close()

    resumed = Database(settings)
    resumed_ledger = ConnectionLedger(resumed)

    async def observe_resumed_fixture() -> None:
        assert resumed_ledger.outstanding == resumed.units_in_flight() == 0
        assert resumed.writer_is_free()

    try:
        with pytest.raises(RunEventPositionRejected):
            await prepare_run_event_positions(
                resumed, OPERATION, "c" * 64, observe_resumed_fixture
            )
        preserved = await positioned_rows(resumed, first.run_id)
        await prepare_run_event_positions(
            resumed, OPERATION, PROOF, observe_resumed_fixture
        )
        complete = await positioned_rows(resumed, first.run_id)
        await prepare_run_event_positions(
            resumed, OPERATION, PROOF, observe_resumed_fixture
        )
        repeated = await positioned_rows(resumed, first.run_id)
        sibling_positions = await positioned_rows(resumed, sibling.run_id)
        empty_positions = await positioned_rows(resumed, empty.run_id)
        final_original = await original_rows(resumed)
        async with resumed.read_snapshot() as reader:
            prepared = await read_position_transition(reader)

        assert prefix == preserved == list(enumerate(ids[:256], start=1))
        assert checkpoint == (256, ids[255], False)
        assert interrupted.ready is False
        assert prepared.ready is True
        assert (prepared.operation, prepared.proof) == (OPERATION, PROOF)
        assert complete == repeated == list(enumerate(ids, start=1))
        assert sibling_positions == [(1, sibling_event)]
        assert empty_positions == []
        assert await run_checkpoint(resumed, empty.run_id) == (0, None, True)
        assert await run_checkpoint(resumed, first.run_id) == (len(ids), ids[-1], True)
        assert final_original == before
        assert await lock_inventory(resumed) == []
        await observe_resumed_fixture()
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_backfill_refuses_event_with_original_run_and_foreign_namespace(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        first = await seed_run(writer, "frozen-first")
        sibling = await seed_run(writer, "foreign-owner")
        mismatched = await seed_event(writer, first, SYSTEM, 8)
        await writer.execute(
            update(event)
            .where(event.c.id == mismatched)
            .values(namespace_id=sibling.namespace_id)
        )
        await mark_frozen_fixture(writer)
    before = await original_rows(database)
    ledger = ConnectionLedger(database)

    async def observe_fixture() -> None:
        assert ledger.outstanding == database.units_in_flight() == 0

    with pytest.raises(RunEventPositionRejected):
        await prepare_run_event_positions(database, OPERATION, PROOF, observe_fixture)
    after = await original_rows(database)
    positioned = await positioned_rows(database, first.run_id)
    async with database.read_snapshot() as reader:
        checkpoint = await read_position_transition(reader)
        saved_state = await reader.scalar(select(run_event_position_state.c.run_id))

    assert before == after
    assert positioned == []
    assert checkpoint == PositionTransition(OPERATION, PROOF, None, False)
    assert saved_state is None
    assert await lock_inventory(database) == []
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_native_positions_require_positive_signed_integer_storage(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        scope = await seed_run(writer)
        identity = await seed_event(writer, scope, SYSTEM, 8)

    async def insert_position(value: str) -> None:
        async with database.transaction() as writer:
            await writer.execute(
                insert(run_event_position).values(
                    run_id=scope.run_id,
                    position=literal_column(value),
                    event_id=identity,
                )
            )

    for invalid in ("0", "-1", "'1.5'", str(MAX_POSITION + 1)):
        with pytest.raises(DBAPIError):
            await insert_position(invalid)
    await insert_position(str(MAX_POSITION))
    positions = await positioned_rows(database, scope.run_id)

    assert positions == [(MAX_POSITION, identity)]
    assert type(positions[0][0]) is int
    assert database.units_in_flight() == 0


async def preparation_backend_active(database: Database, backend_pid: int) -> bool:
    async with database.read_transaction() as reader:
        return (
            await reader.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity "
                    "WHERE pid = :pid AND datname = pg_catalog.current_database())"
                ),
                {"pid": backend_pid},
            )
        ) is True


@pytest.mark.asyncio
async def test_preparation_resumes_after_kill_before_acknowledgment(
    database: Database,
) -> None:
    keys = [f"{number:026d}" for number in range(1, 259)]
    async with database.transaction() as writer:
        scope = await seed_run(writer, "crash-frozen")
        for key in reversed(keys):
            await seed_event(writer, scope, SYSTEM, 8, event_id=key)
        await mark_frozen_fixture(writer)
    original = await original_rows(database)
    settings = database.settings
    await database.close()

    observer = Database(settings)
    observation = ConnectionLedger(observer)
    prefix = list(enumerate(keys[:256], start=1))
    try:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.db.run_event_position_crash_probe",
            OPERATION,
            PROOF,
            cwd=Path(__file__).resolve().parents[2],
            env={
                "PATH": os.environ["PATH"],
                DATABASE_URL_VARIABLE: settings.url.render_as_string(
                    hide_password=False
                ),
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            assert child.stdout is not None
            async with asyncio.timeout(20):
                notice, pid = (await child.stdout.readline()).split()
                assert notice == b"commit"
                backend_pid = int(pid)
                if observer.dialect is Dialect.POSTGRESQL:
                    assert backend_pid > 0
                    assert await preparation_backend_active(observer, backend_pid)
                else:
                    assert backend_pid == 0
                assert await positioned_rows(observer, scope.run_id) == prefix
                assert await run_checkpoint(observer, scope.run_id) == (
                    256,
                    keys[255],
                    False,
                )
                async with observer.read_snapshot() as reader:
                    assert await read_position_transition(reader) == PositionTransition(
                        OPERATION, PROOF, None, False
                    )
                assert child.returncode is None
        finally:
            if child.returncode is None:
                child.kill()
            async with asyncio.timeout(10):
                acknowledgment, diagnostics = await child.communicate()

        assert child.returncode == -signal.SIGKILL
        assert acknowledgment == diagnostics == b""
        if observer.dialect is Dialect.POSTGRESQL:
            async with asyncio.timeout(10):
                while await preparation_backend_active(observer, backend_pid):
                    await asyncio.sleep(0.01)
        assert observation.outstanding == observer.units_in_flight() == 0
    finally:
        await observer.close()
    assert observation.opened == observation.closed

    resumed = Database(settings)
    ledger = ConnectionLedger(resumed)
    try:
        loop = asyncio.get_running_loop()
        async with resumed.transaction(admission_deadline=loop.time() + 5) as writer:
            assert await TransitionLocks(writer).acquire_run(scope.run_id, wait=False)
        assert await positioned_rows(resumed, scope.run_id) == prefix

        async def observe_released() -> None:
            assert ledger.outstanding == resumed.units_in_flight() == 0
            assert resumed.writer_is_free()
            assert await lock_inventory(resumed) == []

        expected = list(enumerate(keys, start=1))
        await prepare_run_event_positions(resumed, OPERATION, PROOF, observe_released)
        assert await positioned_rows(resumed, scope.run_id) == expected
        assert await run_checkpoint(resumed, scope.run_id) == (
            len(keys),
            keys[-1],
            True,
        )
        async with resumed.read_snapshot() as reader:
            ready = await read_position_transition(reader)
        assert ready == PositionTransition(OPERATION, PROOF, scope.run_id, True)
        await prepare_run_event_positions(resumed, OPERATION, PROOF, observe_released)
        assert await positioned_rows(resumed, scope.run_id) == expected
        assert await original_rows(resumed) == original
        await observe_released()
    finally:
        await resumed.close()
    assert ledger.opened == ledger.closed


@pytest.mark.asyncio
async def test_cancelled_position_preparation_settles_native_statement(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        scope = await seed_run(writer, "cancel-frozen")
        keys = [f"{number:026d}" for number in range(1, 4)]
        for key in reversed(keys):
            await seed_event(writer, scope, SYSTEM, 8, event_id=key)
        await mark_frozen_fixture(writer)
    before = await original_rows(database)
    ledger = ConnectionLedger(database)

    async def observe_settled() -> None:
        assert ledger.outstanding == database.units_in_flight() == 0
        assert database.writer_is_free()
        assert await lock_inventory(database) == []

    async def verify_uncommitted_batch() -> None:
        assert ledger.outstanding == database.units_in_flight() == 1
        assert await positioned_rows(database, scope.run_id) == []
        async with database.read_snapshot() as reader:
            assert await read_position_transition(reader) == PositionTransition(
                OPERATION, PROOF, None, False
            )

    async def prepare(verify_writer: Verifier | None = None) -> None:
        await prepare_run_event_positions(
            database, OPERATION, PROOF, observe_settled, verify_writer=verify_writer
        )

    await cancel_position_preparation(
        database, scope.run_id, prepare, verify_uncommitted_batch
    )
    await observe_settled()
    assert await positioned_rows(database, scope.run_id) == []
    async with database.read_snapshot() as reader:
        assert await read_position_transition(reader) == PositionTransition(
            OPERATION, PROOF, None, False
        )
        assert await reader.scalar(select(run_event_position_state.c.run_id)) is None

    await prepare()
    await observe_settled()
    assert await positioned_rows(database, scope.run_id) == list(
        enumerate(keys, start=1)
    )
    assert await run_checkpoint(database, scope.run_id) == (len(keys), keys[-1], True)
    async with database.read_snapshot() as reader:
        assert await read_position_transition(reader) == PositionTransition(
            OPERATION, PROOF, scope.run_id, True
        )
    assert await original_rows(database) == before
    await observe_settled()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [PREDECESSOR_REVISION, "head"])
@pytest.mark.parametrize(
    "statement", ["PRAGMA application_id=1", "PRAGMA user_version=1"]
)
async def test_empty_ordinary_schema_with_application_metadata_is_refused(
    tmp_path: Path, target: str, statement: str
) -> None:
    settings = sqlite_settings(tmp_path / "foreign.db")
    path = settings.sqlite_path
    with closing(sqlite3.connect(path)) as foreign:
        foreign.execute(statement).close()
        assert foreign.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone() == (0,)
    path.chmod(0o600)
    before = ordinary_catalog_files(path)
    assert path.name in before
    assert before[path.name][2]
    with pytest.raises(PositionMaintenanceRefused):
        await upgrade_database(settings, target=target)
    assert ordinary_catalog_files(path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [PREDECESSOR_REVISION, "head"])
@pytest.mark.parametrize("companion", ["-wal", "-shm", "-journal"])
async def test_orphaned_ordinary_companion_does_not_create_main(
    tmp_path: Path, target: str, companion: str
) -> None:
    settings = sqlite_settings(tmp_path / "absent.db")
    path = settings.sqlite_path
    path.with_name(path.name + companion).write_bytes(b"orphan")
    before = ordinary_catalog_files(path)
    with pytest.raises(PositionMaintenanceRefused):
        await upgrade_database(settings, target=target)
    assert ordinary_catalog_files(path) == before


def populate_earlier_revision(path: Path) -> None:
    asyncio.run(upgrade_database(sqlite_settings(path), target="0033"))
    with closing(sqlite3.connect(path)) as other:
        assert other.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0033",
        )
        assert other.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["before-preview", "after-preview", "after-empty-file"]
)
async def test_fresh_migration_cannot_change_a_concurrent_predecessor(
    tmp_path: Path, stage: str
) -> None:
    settings = sqlite_settings(tmp_path / "fresh.db")
    path = settings.sqlite_path
    path.touch(mode=0o600)
    if stage != "after-empty-file":
        with closing(sqlite3.connect(path)) as empty:
            empty.execute("VACUUM").close()
    original = path.stat()
    probe = Database(settings)
    ledger = ConnectionLedger(probe)
    engine = probe.writer_engine.sync_engine
    observed: dict[str, tuple[int, int, bytes]] = {}

    def populate(*args: object) -> None:
        assert not observed
        other = get_context("spawn").Process(
            target=populate_earlier_revision, args=(path,)
        )
        other.start()
        try:
            other.join(20)
            assert other.exitcode == 0
        finally:
            if other.is_alive():
                other.terminate()
                other.join(5)
            other.close()
        observed.update(ordinary_catalog_files(path))
        assert observed[path.name][:2] == (original.st_dev, original.st_ino)

    def open_probe(requested: DatabaseSettings) -> Database:
        assert requested == settings
        if stage == "before-preview":
            populate()
        return probe

    if stage != "before-preview":
        listen(engine, "checkout", populate)
    try:
        with pytest.raises(PositionMaintenanceRefused):
            await upgrade_database(settings, open_probe)
    finally:
        if stage != "before-preview":
            remove(engine, "checkout", populate)
        await probe.close()
    assert ledger.opened == ledger.closed
    assert ledger.outstanding == probe.units_in_flight() == 0
    assert probe.writer_is_free()
    assert ledger.checkouts == int(stage != "before-preview")
    assert ordinary_catalog_files(path) == observed
    with closing(sqlite3.connect(path)) as current:
        assert current.execute("PRAGMA journal_mode").fetchone() == ("delete",)


def hold_ordinary_0035_writer(
    path: Path, entered: ProcessEvent, release: ProcessEvent
) -> None:
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE").close()
        assert writer.execute("SELECT version_num FROM alembic_version").fetchone() == (
            PREDECESSOR_REVISION,
        )
        entered.set()
        assert release.wait(20)
        writer.rollback()


@pytest.mark.asyncio
async def test_bare_position_upgrade_refuses_catalog_before_and_after_writer_closes(
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "catalog.db")
    path = settings.sqlite_path
    await upgrade_database(settings, target=PREDECESSOR_REVISION)
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    writer = context.Process(
        target=hold_ordinary_0035_writer, args=(path, entered, release)
    )
    environment = {DATABASE_URL_VARIABLE: str(settings.url)}
    writer.start()
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        before = ordinary_catalog_files(path)
        result = await asyncio.to_thread(run_kora, ["db", "upgrade"], environment)
        assert (result.code, result.stdout) == (78, b"")
        assert ordinary_catalog_files(path) == before
    finally:
        release.set()
        await asyncio.to_thread(writer.join, 5)
        if writer.is_alive():
            writer.terminate()
            await asyncio.to_thread(writer.join, 5)
        assert writer.exitcode == 0
        writer.close()

    before = ordinary_catalog_files(path)
    result = await asyncio.to_thread(run_kora, ["db", "upgrade"], environment)
    assert (result.code, result.stdout) == (78, b"")
    assert ordinary_catalog_files(path) == before


def test_bare_position_upgrade_is_a_physical_no_op_on_ready_0036(
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "ready.db")
    path = settings.sqlite_path
    environment = {DATABASE_URL_VARIABLE: str(settings.url)}
    output = f"{POSITION_REVISION}\n".encode()
    created = run_kora(["db", "upgrade"], environment)
    assert (created.code, created.stdout) == (0, output)
    with closing(sqlite3.connect(path)) as current:
        assert current.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    before = ordinary_catalog_files(path)
    result = run_kora(["db", "upgrade"], environment)
    assert (result.code, result.stdout) == (0, output)
    assert ordinary_catalog_files(path) == before
