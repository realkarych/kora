import asyncio
import os
import secrets
import subprocess
import sysconfig
from collections.abc import AsyncGenerator, Generator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import Connection, NullPool, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.util import await_
from testcontainers.core.config import testcontainers_config

from kora.cel_eval.thread import Evaluator
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import MIGRATION_LOCK_ID, Database, DatabaseSettings, Dialect
from kora.db.first_claim_basis import first_claim_basis_available
from kora.db.first_claim_catalog import postgres_catalog_absent
from kora.db.migrations import current_revision, upgrade_database
from kora.db.migrations.environment import MigrationReport, upgrade_to_head
from kora.db.run_event_maintenance_admission import (
    PREDECESSOR_REVISION,
    PositionMaintenanceRefused,
    PostgreSQLIdentity,
    require_postgresql_fence,
)
from kora.db.run_event_position_reads import (
    PositionTransition,
    read_position_transition,
)
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.db.tables import attempt_dispatcher, attempt_first_claim_basis
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.run_event_position_maintenance import prepare_run_event_positions
from tests.api.deployment_cases import evaluator
from tests.db.closing import ConnectionLedger, narrow_settings
from tests.db.predecessor import PredecessorDbUpgrade, PredecessorInstallation
from tests.db.test_postgres_writer_settings import postgres_driver
from tests.db.test_run_event_position_preparation import original_rows, positioned_rows
from tests.db.test_run_event_reads import SYSTEM, seed_event, seed_run
from tests.engine.claim_support import claim_case, state
from tests.engine.test_run_event_positions import saved_positions
from tests.support.databases import (
    EMPTY_TEMPLATE,
    POSTGRES_IMAGE,
    POSTGRES_PORT,
    POSTGRES_USER,
    RYUK_VARIABLE,
    TEMPLATE_DATABASE,
    PostgresServer,
    SilentPostgresContainer,
)

__all__ = ["evaluator"]

TARGET = "position_managed_fixture"
IMAGE = "position_frozen_fixture"
RESTORED = "position_restored_fixture"
READER = "position_restore_reader"
UNRELATED_TARGET = "position_unrelated_fixture"
FRESH_TARGET = "position_fresh_fixture"
NONEMPTY_TARGET = "position_nonempty_fixture"
KEEPER = "position_keeper"
OWNER = "position_owner"
OLD = "position_old"
NEXT = "position_next"
PREPARED = "position_unsettled_original"
PREPARED_TRANSACTION_SLOTS = 4
OPERATION = "1" * 32
PROOF = "2" * 64
EARLIER = "0" * 25 + "2"
LATE = "0" * 25 + "1"
ROLLED_BACK = "0" * 26
CLAIM_READ_RELATIONS = (
    "public.alembic_version, public.attempt, public.attempt_claim_read_admission, "
    "public.attempt_dispatcher, public.attempt_first_claim_basis, public.event, "
    "public.graph, public.graph_version, public.graph_version_read_admission, "
    "public.graph_version_resource_owner, public.namespace, public.node_instance, "
    "public.price_table, public.run, public.run_inputs, public.worker, "
    "public.worker_incarnation"
)
ROLE_BOUNDARY = text("""
    SELECT CURRENT_USER, SESSION_USER, r.rolsuper,
           pg_catalog.pg_has_role(CURRENT_USER, :owner, 'MEMBER')
    FROM pg_catalog.pg_roles AS r WHERE r.rolname = CURRENT_USER
    """)
FROZEN_REVISION = text("SELECT version_num FROM public.alembic_version")
NATIVE_IDENTITY = text("""
    SELECT d.oid, (pg_catalog.pg_control_system()).system_identifier,
           pg_catalog.to_char(pg_catalog.pg_postmaster_start_time() AT TIME ZONE 'UTC',
                              'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
           (pg_catalog.pg_control_checkpoint()).timeline_id
    FROM pg_catalog.pg_database d
    WHERE d.datname = pg_catalog.current_database()
    """)
TARGET_LEASE_COUNT = text("""
    SELECT count(*) FROM pg_catalog.pg_locks
    WHERE locktype = 'advisory' AND objid = :key
      AND database = (
          SELECT oid FROM pg_catalog.pg_database WHERE datname = :catalog
      )
    """)
TARGET_SESSION_COUNT = text("""
    SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE datname = :catalog
    """)
TARGET_PREPARED_COUNT = text("""
    SELECT count(*) FROM pg_catalog.pg_prepared_xacts WHERE database = :catalog
    """)


@pytest.fixture(scope="module")
def prepared_postgres_server() -> Generator[PostgresServer]:
    if os.environ.get(RYUK_VARIABLE) is None:
        testcontainers_config.ryuk_disabled = True
    password = secrets.token_urlsafe(24)
    container = SilentPostgresContainer(
        image=POSTGRES_IMAGE,
        port=POSTGRES_PORT,
        username=POSTGRES_USER,
        password=password,
        dbname=TEMPLATE_DATABASE,
        driver="asyncpg",
    ).with_command(
        ["postgres", "-c", f"max_prepared_transactions={PREPARED_TRANSACTION_SLOTS}"]
    )
    try:
        container.start()
        server = PostgresServer(
            host=container.get_container_host_ip(),
            port=container.get_exposed_port(POSTGRES_PORT),
            password=password,
            fresh_password=secrets.token_urlsafe(24),
        )
        server.wait_ready()
        yield server
    finally:
        container.stop()


@asynccontextmanager
async def administration(
    server: PostgresServer, target: str | None = None
) -> AsyncGenerator[AsyncConnection]:
    url = server.admin_url() if target is None else server.url_for(target)
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class ManagedInstallation:
    identity: PostgreSQLIdentity
    keeper: DatabaseSettings
    original: DatabaseSettings
    successor: DatabaseSettings


@asynccontextmanager
async def managed_installation(
    server: PostgresServer, predecessor: PredecessorDbUpgrade
) -> AsyncGenerator[ManagedInstallation]:
    keeper_password = secrets.token_urlsafe(24)
    original_password = secrets.token_urlsafe(24)
    successor_password = secrets.token_urlsafe(24)
    await server.create_database_in_loop(TARGET, EMPTY_TEMPLATE)
    try:
        async with administration(server) as admin:
            for statement in (
                f"CREATE ROLE {OWNER} NOLOGIN",
                f"CREATE ROLE {KEEPER} LOGIN PASSWORD '{keeper_password}' "
                f"IN ROLE {OWNER}",
                f"CREATE ROLE {OLD} LOGIN PASSWORD '{original_password}'",
                f"CREATE ROLE {NEXT} NOLOGIN PASSWORD '{successor_password}'",
                f"ALTER DATABASE {TARGET} OWNER TO {OWNER}",
                f"REVOKE CONNECT ON DATABASE {TARGET} FROM PUBLIC",
                f"GRANT CONNECT ON DATABASE {TARGET} TO {KEEPER}, {OLD}",
                f"ALTER ROLE {KEEPER} IN DATABASE {TARGET} SET ROLE TO {OWNER}",
            ):
                (await admin.exec_driver_sql(statement)).close()
        keeper = DatabaseSettings(
            server.url_for(TARGET).set(username=KEEPER, password=keeper_password),
            Dialect.POSTGRESQL,
        )
        original = DatabaseSettings(
            server.url_for(TARGET).set(username=OLD, password=original_password),
            Dialect.POSTGRESQL,
        )
        successor = DatabaseSettings(
            server.url_for(TARGET).set(username=NEXT, password=successor_password),
            Dialect.POSTGRESQL,
        )
        result = await asyncio.to_thread(
            predecessor,
            {"KORA_DATABASE_URL": keeper.url.render_as_string(hide_password=False)},
        )
        assert result.code == 0, result.stderr.decode()
        assert result.stdout == f"{PREDECESSOR_REVISION}\n".encode()
        async with administration(server, TARGET) as admin:
            assert await postgres_catalog_absent(admin)
            for statement in (
                f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO {OWNER}",
                "GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_checkpoint() "
                f"TO {OWNER}",
                f"GRANT USAGE ON SCHEMA public TO {OLD}",
                f"GRANT SELECT ON {CLAIM_READ_RELATIONS} TO {OLD}",
                "GRANT INSERT ON public.event, public.attempt_dispatcher, "
                f"public.attempt_first_claim_basis TO {OLD}",
                "GRANT UPDATE ON public.attempt, public.attempt_claim_read_admission, "
                f"public.attempt_dispatcher, public.worker TO {OLD}",
            ):
                (await admin.exec_driver_sql(statement)).close()
            with await admin.execute(NATIVE_IDENTITY) as native:
                oid, system, generation, timeline = native.one()
        identity = PostgreSQLIdentity(
            backend="postgresql",
            catalog=TARGET,
            oid=oid,
            system_identifier=system,
            primary_generation=generation,
            timeline=timeline,
            maintenance_login=KEEPER,
            original_login=OLD,
            successor_login=NEXT,
            catalog_owner=OWNER,
        )
        yield ManagedInstallation(identity, keeper, original, successor)
    finally:
        await server.drop_database_in_loop(TARGET)
        async with administration(server) as admin:
            for role in (NEXT, OLD, KEEPER, OWNER):
                (await admin.exec_driver_sql(f"DROP ROLE IF EXISTS {role}")).close()


async def target_state(server: PostgresServer) -> tuple[object, object]:
    async with administration(server, TARGET) as admin:
        return (
            await admin.scalar(FROZEN_REVISION),
            await admin.scalar(
                text("SELECT to_regclass('public.run_event_position') IS NOT NULL")
            ),
        )


async def assert_backend_released(server: PostgresServer, catalog: str) -> None:
    async with administration(server) as admin:
        assert await admin.scalar(TARGET_SESSION_COUNT, {"catalog": catalog}) == 0
        assert await admin.scalar(TARGET_PREPARED_COUNT, {"catalog": catalog}) == 0
        assert (
            await admin.scalar(
                TARGET_LEASE_COUNT, {"catalog": catalog, "key": MIGRATION_LOCK_ID}
            )
            == 0
        )


async def assert_unrelated_inventory(server: PostgresServer, count: int) -> None:
    async with administration(server) as observer:
        catalog = {"catalog": UNRELATED_TARGET}
        assert await observer.scalar(TARGET_SESSION_COUNT, catalog) == count
        assert await observer.scalar(TARGET_PREPARED_COUNT, catalog) == count


@asynccontextmanager
async def unrelated_postgres_work(
    server: PostgresServer, count: int
) -> AsyncGenerator[None]:
    await server.create_database_in_loop(UNRELATED_TARGET, EMPTY_TEMPLATE)
    engine = create_async_engine(server.url_for(UNRELATED_TARGET), poolclass=NullPool)
    prepared: list[str] = []
    rows = text("SELECT count(*) FROM public.pending_work")
    try:
        async with administration(server, UNRELATED_TARGET) as admin:
            (
                await admin.exec_driver_sql(
                    "CREATE TABLE public.pending_work (id integer PRIMARY KEY)"
                )
            ).close()
        async with AsyncExitStack() as active_sessions:
            for _ in range(count):
                connection = await active_sessions.enter_async_context(engine.connect())
                assert await connection.scalar(rows) == 0
            async with engine.connect() as writer:
                for index in range(count):
                    statement = text("INSERT INTO public.pending_work VALUES (:id)")
                    (await writer.execute(statement, {"id": index})).close()
                    name = f"position_unrelated_{index}"
                    (
                        await writer.exec_driver_sql(f"PREPARE TRANSACTION '{name}'")
                    ).close()
                    prepared.append(name)
                    await writer.rollback()
            await assert_unrelated_inventory(server, count)
            yield
            await assert_unrelated_inventory(server, count)
    finally:
        try:
            await engine.dispose()
            async with administration(server, UNRELATED_TARGET) as admin:
                for name in prepared:
                    (await admin.exec_driver_sql(f"ROLLBACK PREPARED '{name}'")).close()
                assert await admin.scalar(rows) == 0
            await assert_backend_released(server, UNRELATED_TARGET)
        finally:
            await server.drop_database_in_loop(UNRELATED_TARGET)


async def claim_receipt_rows(
    database: Database, dispatcher_id: str
) -> tuple[dict[str, object], dict[str, object]]:
    async with database.read_snapshot() as reader:
        with await reader.execute(
            select(attempt_dispatcher).where(attempt_dispatcher.c.id == dispatcher_id)
        ) as receipts:
            receipt = dict(receipts.mappings().one())
        with await reader.execute(
            select(attempt_first_claim_basis).where(
                attempt_first_claim_basis.c.dispatcher_id == dispatcher_id
            )
        ) as bases:
            basis = dict(bases.mappings().one())
    return receipt, basis


async def assert_claim_role(database: Database, login: str) -> None:
    async with database.read_transaction() as reader:
        with await reader.execute(ROLE_BOUNDARY, {"owner": OWNER}) as roles:
            assert tuple(roles.one()) == (login, login, False, False)


async def assert_empty_artifact_inventory(database: Database) -> None:
    async with database.read_snapshot() as reader:
        assert await reader.scalar(
            text("""
                SELECT NOT EXISTS (SELECT 1 FROM public.artifact_version)
                   AND NOT EXISTS (SELECT 1 FROM public.artifact_lineage)
                   AND NOT EXISTS (SELECT 1 FROM public.approval_request
                                   WHERE context_artifact_version_id IS NOT NULL)
                """)
        )


async def restore_before_release(
    server: PostgresServer, installation: ManagedInstallation
) -> None:
    keeper = Database(installation.keeper)
    try:
        async with keeper.migration_connection() as connection:
            await connection.run_sync(
                require_postgresql_fence, installation.identity, inventory=True
            )
    finally:
        await keeper.close()
    await assert_backend_released(server, TARGET)
    await server.create_database_in_loop(RESTORED, IMAGE)


@asynccontextmanager
async def isolated_reader(
    server: PostgresServer, installation: ManagedInstallation
) -> AsyncGenerator[Database]:
    password = secrets.token_urlsafe(24)
    async with AsyncExitStack() as cleanup:
        async with administration(server) as admin:
            (
                await admin.exec_driver_sql(
                    f"CREATE ROLE {READER} LOGIN PASSWORD '{password}'"
                )
            ).close()
        cleanup.push_async_callback(drop_restore_reader, server)
        await restore_before_release(server, installation)
        cleanup.push_async_callback(server.drop_database_in_loop, RESTORED)
        async with administration(server, RESTORED) as admin:
            for statement in (
                f"REVOKE ALL ON DATABASE {RESTORED} FROM PUBLIC",
                f"GRANT CONNECT ON DATABASE {RESTORED} TO {READER}",
                f"GRANT USAGE ON SCHEMA public TO {READER}",
                f"GRANT SELECT ON {CLAIM_READ_RELATIONS}, public.artifact_version, "
                f"public.artifact_lineage, public.approval_request TO {READER}",
            ):
                (await admin.exec_driver_sql(statement)).close()
        restored = Database(
            DatabaseSettings(
                server.url_for(RESTORED).set(username=READER, password=password),
                Dialect.POSTGRESQL,
            )
        )
        try:
            await assert_claim_role(restored, READER)
            async with restored.read_transaction() as reader:
                assert await reader.scalar(
                    text("""
                        SELECT current_database() = :restored
                           AND NOT has_database_privilege(:target, 'CONNECT')
                           AND NOT has_database_privilege(:image, 'CONNECT')
                           AND NOT EXISTS (
                               SELECT 1 FROM pg_catalog.pg_class
                               WHERE relnamespace = 'public'::regnamespace
                                 AND relkind = 'r'
                                 AND has_table_privilege(
                                       oid, 'INSERT,UPDATE,DELETE,TRUNCATE'
                                   )
                           )
                        """),
                    {"restored": RESTORED, "target": TARGET, "image": IMAGE},
                )
            yield restored
        finally:
            await restored.close()
        await assert_backend_released(server, RESTORED)


async def drop_restore_reader(server: PostgresServer) -> None:
    async with administration(server) as admin:
        (await admin.exec_driver_sql(f"DROP ROLE {READER}")).close()


async def release_managed_successor(server: PostgresServer) -> None:
    async with administration(server, TARGET) as admin:
        for statement in (
            f"GRANT USAGE ON SCHEMA public TO {NEXT}",
            f"GRANT SELECT ON {CLAIM_READ_RELATIONS}, public.run_event_position, "
            "public.run_event_position_state, public.run_event_position_transition "
            f"TO {NEXT}",
        ):
            (await admin.exec_driver_sql(statement)).close()
    async with administration(server) as admin:
        for statement in (
            f"ALTER ROLE {KEEPER} NOLOGIN",
            f"REVOKE CONNECT ON DATABASE {TARGET} FROM {KEEPER}, {OLD}",
            f"GRANT CONNECT ON DATABASE {TARGET} TO {NEXT}",
            f"ALTER ROLE {NEXT} LOGIN",
        ):
            (await admin.exec_driver_sql(statement)).close()


async def prepare_schema(
    database: Database, identity: PostgreSQLIdentity
) -> MigrationReport:
    def verify(connection: Connection) -> None:
        require_postgresql_fence(connection, identity)

    async with database.migration_connection() as connection:
        native = postgres_driver(
            (await connection.get_raw_connection()).driver_connection
        )
        await connection.run_sync(require_postgresql_fence, identity, inventory=True)
        assert (
            await connection.scalar(
                TARGET_LEASE_COUNT,
                {"catalog": identity.catalog, "key": MIGRATION_LOCK_ID},
            )
            == 1
        )
        report = await connection.run_sync(
            upgrade_to_head, "head", ((OPERATION, PROOF), verify)
        )
        assert (
            postgres_driver((await connection.get_raw_connection()).driver_connection)
            is native
        )
        return report


@pytest.mark.asyncio
async def test_managed_postgres_waits_for_original_work_and_resumes_native_positions(
    prepared_postgres_server: PostgresServer,
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    catalog_predecessor_installation: PredecessorInstallation,
    evaluator: Evaluator,
) -> None:
    server = prepared_postgres_server
    async with (
        managed_installation(server, catalog_predecessor_db_upgrade) as installation,
        AsyncExitStack() as frozen,
    ):
        database = Database(narrow_settings(installation.keeper, pool_size=1))
        ledger = ConnectionLedger(database)
        original = create_async_engine(installation.original.url, poolclass=NullPool)
        try:
            case = await claim_case(database, evaluator)
            parent = case.binding.run
            original_claim = Database(
                narrow_settings(installation.original, pool_size=1)
            )
            try:
                await assert_claim_role(original_claim, OLD)
                claim = await case.claim(original_claim)
                assert claim.outcome is ClaimOutcome.GRANTED
                assert claim.delivery is not None
                dispatcher_id = claim.delivery.system.dispatcher_id
                original_receipt = await claim_receipt_rows(
                    original_claim, dispatcher_id
                )
            finally:
                await original_claim.close()
            async with database.transaction() as writer:
                scope = await seed_run(writer, "managed-position")
                await seed_event(writer, scope, SYSTEM, 0, event_id=EARLIER)
            assert parent.run_id < scope.run_id
            async with original.connect() as old_writer:
                await seed_event(old_writer, scope, SYSTEM, 0, event_id=ROLLED_BACK)
                async with administration(server) as admin:
                    (await admin.exec_driver_sql(f"ALTER ROLE {OLD} NOLOGIN")).close()
                with pytest.raises(PositionMaintenanceRefused):
                    await prepare_schema(database, installation.identity)
                assert await target_state(server) == (PREDECESSOR_REVISION, False)
                await old_writer.rollback()
                await seed_event(old_writer, scope, SYSTEM, 0, event_id=LATE)
                with pytest.raises(PositionMaintenanceRefused):
                    await prepare_schema(database, installation.identity)
                assert await target_state(server) == (PREDECESSOR_REVISION, False)
                (
                    await old_writer.exec_driver_sql(
                        f"PREPARE TRANSACTION '{PREPARED}'"
                    )
                ).close()
                await old_writer.rollback()

            with pytest.raises(DBAPIError, match="not permitted to log in"):
                async with original.connect():
                    raise AssertionError("The original role reconnected.")
            try:
                with pytest.raises(PositionMaintenanceRefused):
                    await prepare_schema(database, installation.identity)
                assert await target_state(server) == (PREDECESSOR_REVISION, False)
            finally:
                async with administration(server, TARGET) as admin:
                    (
                        await admin.exec_driver_sql(f"COMMIT PREPARED '{PREPARED}'")
                    ).close()

            foreign = installation.identity.model_copy(
                update={"timeline": installation.identity.timeline + 1}
            )
            with pytest.raises(PositionMaintenanceRefused):
                await prepare_schema(database, foreign)
            assert await target_state(server) == (PREDECESSOR_REVISION, False)

            async with unrelated_postgres_work(server, 1):
                async with database.migration_connection() as connection:
                    await connection.run_sync(
                        require_postgresql_fence, installation.identity, inventory=True
                    )
                assert await target_state(server) == (PREDECESSOR_REVISION, False)
            before = await original_rows(database)
            assert [row["id"] for row in before if row["run_id"] == scope.run_id] == [
                LATE,
                EARLIER,
            ]
            assert all(row["id"] != ROLLED_BACK for row in before)
            await assert_empty_artifact_inventory(database)
            expected = await state(database)
            await database.close()
            assert ledger.opened == ledger.closed
            assert ledger.outstanding == database.units_in_flight() == 0
            await assert_backend_released(server, TARGET)
            await server.create_database_in_loop(IMAGE, TARGET)
            frozen.push_async_callback(server.drop_database_in_loop, IMAGE)
            async with administration(server) as admin:
                (
                    await admin.exec_driver_sql(
                        f"REVOKE ALL ON DATABASE {IMAGE} FROM PUBLIC"
                    )
                ).close()
                (
                    await admin.exec_driver_sql(
                        f"ALTER DATABASE {IMAGE} ALLOW_CONNECTIONS FALSE"
                    )
                ).close()
            async with isolated_reader(server, installation) as restored:
                await assert_empty_artifact_inventory(restored)
                assert await state(restored) == expected
                prior = catalog_predecessor_installation
                result = await asyncio.to_thread(
                    subprocess.run,
                    [
                        str(prior.python),
                        "-I",
                        str(Path(__file__).with_name("run_event_postgres_restore.py")),
                        str(prior.source),
                        sysconfig.get_path("purelib"),
                    ],
                    env={
                        "PATH": os.environ["PATH"],
                        "KORA_DATABASE_URL": restored.settings.url.render_as_string(
                            hide_password=False
                        ),
                    },
                    input=(
                        case.query.model_dump_json()
                        + "\n"
                        + case.principal.model_dump_json()
                        + "\n"
                        + "\n".join(str(row["id"]) for row in before)
                    ).encode(),
                    capture_output=True,
                    timeout=60,
                    check=False,
                )
                assert result.returncode == 0, "The installed 0035 restore failed."
                assert result.stdout == sha256(claim.delivery.encode()).digest()
                assert await state(restored) == expected
                assert (
                    await claim_receipt_rows(restored, dispatcher_id)
                    == original_receipt
                )
                await assert_empty_artifact_inventory(restored)
            await assert_backend_released(server, IMAGE)
            await assert_backend_released(server, TARGET)
            database = Database(narrow_settings(installation.keeper, pool_size=1))
            ledger = ConnectionLedger(database)
            async with unrelated_postgres_work(server, PREPARED_TRANSACTION_SLOTS):
                report = await prepare_schema(database, installation.identity)
            assert (report.from_revision, report.to_revision, report.steps) == (
                PREDECESSOR_REVISION,
                POSITION_REVISION,
                1,
            )

            async def check_boundary() -> None:
                assert ledger.outstanding == database.units_in_flight() == 0

            async def verify_writer(connection: AsyncConnection) -> None:
                await connection.run_sync(
                    require_postgresql_fence, installation.identity
                )

            assert await original_rows(database) == before
            async with administration(server) as admin:
                (await admin.exec_driver_sql(f"ALTER ROLE {OLD} LOGIN")).close()
            try:
                with pytest.raises(PositionMaintenanceRefused):
                    await prepare_run_event_positions(
                        database,
                        OPERATION,
                        PROOF,
                        check_boundary,
                        verify_writer=verify_writer,
                    )
                assert await positioned_rows(database, scope.run_id) == []
                async with database.read_transaction() as reader:
                    staged = await read_position_transition(reader)
                    with pytest.raises(ClaimSourcesRejected):
                        await first_claim_basis_available(reader)
                assert staged == PositionTransition(OPERATION, PROOF, None, False)
            finally:
                async with administration(server) as admin:
                    (await admin.exec_driver_sql(f"ALTER ROLE {OLD} NOLOGIN")).close()

            ready_to_resume = await prepare_schema(database, installation.identity)
            assert ready_to_resume.steps == 0
            await prepare_run_event_positions(
                database, OPERATION, PROOF, check_boundary, verify_writer=verify_writer
            )
            assert await positioned_rows(database, scope.run_id) == [
                (1, LATE),
                (2, EARLIER),
            ]
            assert await original_rows(database) == before
            repeated = await prepare_schema(database, installation.identity)
            assert repeated.steps == 0
            async with database.read_transaction() as reader:
                assert await first_claim_basis_available(reader)
                assert await postgres_catalog_absent(reader)
                assert await read_position_transition(reader) == PositionTransition(
                    OPERATION, PROOF, scope.run_id, True
                )
        finally:
            await original.dispose()
            await database.close()

        assert ledger.outstanding == database.units_in_flight() == 0
        assert ledger.opened == ledger.closed
        await assert_backend_released(server, TARGET)

        successor_probe = create_async_engine(
            installation.successor.url, poolclass=NullPool
        )
        try:
            with pytest.raises(DBAPIError, match="not permitted to log in"):
                async with successor_probe.connect():
                    raise AssertionError("The successor role connected before release.")
        finally:
            await successor_probe.dispose()

        await release_managed_successor(server)
        with pytest.raises(DBAPIError, match="not permitted to log in"):
            await restore_before_release(server, installation)
        await assert_backend_released(server, RESTORED)
        successor = Database(narrow_settings(installation.successor, pool_size=1))
        reopened_ledger = ConnectionLedger(successor)
        try:
            await assert_claim_role(successor, NEXT)
            assert (
                await claim_receipt_rows(successor, dispatcher_id) == original_receipt
            )
            assert await original_rows(successor) == before
            positioned_claim = await saved_positions(
                successor, parent.namespace_id, parent.run_id
            )
            [claim_event] = [
                row["id"]
                for row in before
                if row["run_id"] == parent.run_id and row["kind"] == "attempt.claimed"
            ]
            assert positioned_claim.high_water == 1
            assert positioned_claim.positions == ((1, claim_event, "attempt.claimed"),)

            replay = await case.claim(successor)
            assert replay.outcome is ClaimOutcome.REPLAYED
            assert replay.delivery == claim.delivery
            assert (
                await claim_receipt_rows(successor, dispatcher_id) == original_receipt
            )
            assert await original_rows(successor) == before
            assert await saved_positions(
                successor, parent.namespace_id, parent.run_id
            ) == (positioned_claim)
        finally:
            await successor.close()
        assert reopened_ledger.outstanding == successor.units_in_flight() == 0
        assert reopened_ledger.opened == reopened_ledger.closed
        await assert_backend_released(server, TARGET)


@pytest.mark.asyncio
async def test_fresh_postgres_refuses_a_catalog_with_a_large_object(
    postgres_server: PostgresServer,
) -> None:
    server = postgres_server
    await server.create_database_in_loop(NONEMPTY_TARGET, EMPTY_TEMPLATE)
    try:
        settings = await server.prepare_fresh_database(NONEMPTY_TARGET)
        payload = b"owned native large object"
        async with administration(server, NONEMPTY_TARGET) as admin:
            object_id = await admin.scalar(
                text("SELECT pg_catalog.lo_from_bytea(0, :payload)"),
                {"payload": payload},
            )
            assert type(object_id) is int
        with pytest.raises(PositionMaintenanceRefused):
            await upgrade_database(settings)
        await assert_backend_released(server, NONEMPTY_TARGET)
        async with administration(server, NONEMPTY_TARGET) as admin:
            assert await admin.run_sync(current_revision) is None
            assert (
                await admin.scalar(
                    text("SELECT pg_catalog.lo_get(:identity)"), {"identity": object_id}
                )
                == payload
            )
    finally:
        await server.drop_database_in_loop(NONEMPTY_TARGET)


@pytest.mark.asyncio
async def test_fresh_postgres_loses_native_authority_after_first_revision_commit(
    postgres_server: PostgresServer,
) -> None:
    server = postgres_server
    await server.create_database_in_loop(FRESH_TARGET, EMPTY_TEMPLATE)
    try:
        settings = await server.prepare_fresh_database(FRESH_TARGET)
        database = Database(narrow_settings(settings, pool_size=1))
        ledger = ConnectionLedger(database)
        stamp_written = False
        power_withdrawn = False

        def observe_stamp(
            connection: Connection, cursor: object, statement: str, *args: object
        ) -> None:
            nonlocal stamp_written
            if statement.startswith("INSERT INTO alembic_version "):
                stamp_written = True

        async def withdraw_authority() -> None:
            competitor = create_async_engine(settings.url, poolclass=NullPool)
            try:
                with pytest.raises(DBAPIError, match="too many connections"):
                    async with competitor.connect():
                        raise AssertionError("A second login opened the fresh catalog.")
            finally:
                await competitor.dispose()
            async with administration(server, FRESH_TARGET) as observer:
                assert await observer.run_sync(current_revision) == "0001"
                assert (
                    await observer.scalar(
                        TARGET_LEASE_COUNT,
                        {"catalog": FRESH_TARGET, "key": MIGRATION_LOCK_ID},
                    )
                    == 1
                )
            async with administration(server) as admin:
                (
                    await admin.exec_driver_sql(
                        f"ALTER DATABASE {FRESH_TARGET} CONNECTION LIMIT 2"
                    )
                ).close()

        def change_before_next_dispatch(
            connection: Connection, cursor: object, statement: str, *args: object
        ) -> None:
            nonlocal power_withdrawn
            driver = postgres_driver(connection.connection.driver_connection)
            if stamp_written and not power_withdrawn and not driver.is_in_transaction():
                power_withdrawn = True
                await_(withdraw_authority())

        engine = database.writer_engine.sync_engine
        event.listen(engine, "after_cursor_execute", observe_stamp)
        event.listen(engine, "before_cursor_execute", change_before_next_dispatch)
        try:
            with pytest.raises(PositionMaintenanceRefused):
                async with database.migration_connection() as connection:
                    await connection.run_sync(upgrade_to_head)
        finally:
            event.remove(engine, "after_cursor_execute", observe_stamp)
            event.remove(engine, "before_cursor_execute", change_before_next_dispatch)
            await database.close()

        assert stamp_written
        assert power_withdrawn
        assert ledger.opened == ledger.closed == 1
        assert ledger.outstanding == database.units_in_flight() == 0
        await assert_backend_released(server, FRESH_TARGET)
        async with administration(server) as admin:
            (
                await admin.exec_driver_sql(
                    f"ALTER DATABASE {FRESH_TARGET} CONNECTION LIMIT 1"
                )
            ).close()
        with pytest.raises(PositionMaintenanceRefused):
            await upgrade_database(settings)
        async with administration(server, FRESH_TARGET) as observer:
            assert await observer.run_sync(current_revision) == "0001"
            assert not await observer.scalar(
                text("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'price_table'
                      AND column_name = 'version'
                )
                """)
            )
            assert not await observer.scalar(
                text("SELECT to_regclass('public.run_event_position') IS NOT NULL")
            )
        await assert_backend_released(server, FRESH_TARGET)
    finally:
        await server.drop_database_in_loop(FRESH_TARGET)
