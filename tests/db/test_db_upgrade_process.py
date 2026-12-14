import asyncio
import json
import sqlite3
import stat
from collections.abc import Mapping
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError

from kora.db.connection import Database, DatabaseSettings, Dialect, parse_database_url
from kora.db.migrations import current_revision, upgrade_database
from kora.db.run_event_page_v1 import RUN_EVENT_REVISION
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.db.tables import namespace, price_table, run_event_position_transition
from tests.db.closing import legacy_preparation, sqlite_companions
from tests.db.predecessor import PredecessorDbUpgrade
from tests.db.seed import START, Seeder, seed_predecessor
from tests.db.test_pricing_migration import price_check, retained_index_progress
from tests.observability.conftest import ProcessResult, run_kora

HIDDEN_MARKER: str = "PASSWORD-MARKER-4471"
USER_MARKER: str = "usermarker4472"
HOST_MARKER: str = "hostmarker4473.invalid"
CONFIGURATION_PREFIX: str = "kora: invalid database configuration: KORA_DATABASE_URL: "
DEBUG_ENVIRONMENT: dict[str, str] = {
    "KORA_LOG_LEVEL": "DEBUG",
    "KORA_LOG_THIRD_PARTY": "sqlalchemy=DEBUG,alembic=DEBUG,asyncio=DEBUG",
    "KORA_LOG_COMPONENT_LEVELS": "db=DEBUG",
}


def upgrade(environment: Mapping[str, str]) -> ProcessResult:
    return run_kora(["db", "upgrade"], {**DEBUG_ENVIRONMENT, **environment})


def sqlite_url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path}"


def records(result: ProcessResult) -> list[dict[str, object]]:
    return [json.loads(line) for line in result.stderr_lines() if line.startswith("{")]


def events(result: ProcessResult) -> list[str]:
    return [str(record["event"]) for record in records(result)]


@pytest.mark.parametrize("initial", ["missing", "empty-file", "empty-catalog"])
def test_db_upgrade_succeeds_and_reruns_as_a_no_op(
    tmp_path: Path, initial: str
) -> None:
    path = tmp_path / "kora.db"
    if initial == "empty-file":
        path.touch(mode=0o600)
    if initial == "empty-catalog":
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("VACUUM").close()
        path.chmod(0o600)
    environment = {"KORA_DATABASE_URL": sqlite_url(path)}

    first = upgrade(environment)
    second = upgrade(environment)

    assert (first.code, first.stdout) == (0, f"{POSITION_REVISION}\n".encode())
    assert (second.code, second.stdout) == (0, f"{POSITION_REVISION}\n".encode())
    assert "db.migration.started" in events(first)
    assert "db.migration.finished" in events(first)
    assert [name for name in events(second) if name.startswith("db.migration.")] == [
        "db.migration.started",
        "db.migration.finished",
    ]
    first_finished = [
        record
        for record in records(first)
        if record["event"] == "db.migration.finished"
    ]
    second_finished = [
        record
        for record in records(second)
        if record["event"] == "db.migration.finished"
    ]
    assert first_finished[0]["steps"] == 36
    assert second_finished[0]["steps"] == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with closing(sqlite3.connect(path)) as connection:
        version = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchall()
    assert version == [(POSITION_REVISION,)]


@pytest.mark.asyncio
async def test_db_upgrade_refuses_multiple_revision_stamps_without_effects(
    database_settings: DatabaseSettings,
) -> None:
    settings = database_settings
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            assert await writer.run_sync(current_revision) == POSITION_REVISION
            (
                await writer.execute(
                    text("INSERT INTO alembic_version (version_num) VALUES ('0033')")
                )
            ).close()
            with await writer.execute(run_event_position_transition.select()) as rows:
                transition = rows.one()
    finally:
        await database.close()

    environment = {
        "KORA_DATABASE_URL": settings.url.render_as_string(hide_password=False)
    }
    sqlite = settings.dialect is Dialect.SQLITE
    image = settings.sqlite_path.read_bytes() if sqlite else None
    result = await asyncio.to_thread(upgrade, environment)
    assert (result.code, result.stdout) == (78, b"")
    failures = [
        record for record in records(result) if record["event"] == "db.migration.failed"
    ]
    (failure,) = failures
    chain = cast(list[dict[str, object]], failure["exception"])
    assert [error["type"] for error in chain] == ["RunEventPositionRejected"]
    assert "db.migration.started" not in events(result)
    assert "db.migration.finished" not in events(result)

    if sqlite:
        serving = await asyncio.to_thread(run_kora, ["api", "--port", "0"], environment)
        assert (serving.code, serving.stdout) == (78, b"")
        assert [
            r["reason"] for r in records(serving) if r["event"] == "api.serving_refused"
        ] == ["sqlite_unprepared"]
        assert "api.serving_bound" not in events(serving)
        assert settings.sqlite_path.read_bytes() == image
        assert not sqlite_companions(database)

    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            with await reader.execute(
                text("SELECT version_num FROM alembic_version")
            ) as rows:
                assert sorted(rows.scalars()) == ["0033", POSITION_REVISION]
            with await reader.execute(run_event_position_transition.select()) as rows:
                assert rows.one() == transition
    finally:
        await reopened.close()


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "not a url",
        "mysql://x:y@h:1/d",
        "sqlite+aiosqlite://",
        "sqlite+aiosqlite:///:memory:",
        f"sqlite+aiosqlite://{HOST_MARKER}/path.db",
        f"postgresql+asyncpg://{USER_MARKER}:{HIDDEN_MARKER}@{HOST_MARKER}/db",
        f"postgresql+asyncpg://{USER_MARKER}@{HOST_MARKER}:5432/db",
        f"postgresql+asyncpg://{USER_MARKER}:@{HOST_MARKER}:5432/db",
        f"postgresql+asyncpg://{USER_MARKER}:{HIDDEN_MARKER}@{HOST_MARKER}:abc/db",
        f"postgresql+asyncpg://{USER_MARKER}:{HIDDEN_MARKER}@{HOST_MARKER}:/db",
        f"postgresql://{USER_MARKER}:{HIDDEN_MARKER}@{HOST_MARKER}:5432/db",
    ],
)
def test_db_upgrade_rejects_invalid_configuration_with_one_line(
    value: str | None,
) -> None:
    environment = {} if value is None else {"KORA_DATABASE_URL": value}

    result = upgrade(environment)

    text = result.stderr.decode("utf-8")
    assert result.code == 78
    assert result.stdout == b""
    configuration_lines = [
        line for line in result.stderr_lines() if line.startswith(CONFIGURATION_PREFIX)
    ]
    assert len(configuration_lines) == 1
    assert HIDDEN_MARKER not in text
    assert USER_MARKER not in text
    assert HOST_MARKER not in text
    assert events(result)[-1] == "process.stopped"


def test_db_upgrade_unreachable_database_exits_seventy_without_the_url() -> None:
    url = (
        f"postgresql+asyncpg://{USER_MARKER}:{HIDDEN_MARKER}@127.0.0.1:1/{USER_MARKER}"
    )

    result = upgrade({"KORA_DATABASE_URL": url})

    text = result.stderr.decode("utf-8")
    assert result.code == 70
    assert result.stdout == b""
    assert events(result).count("db.migration.failed") == 1
    assert events(result).count("process.failed") == 1
    assert HIDDEN_MARKER not in text
    assert USER_MARKER not in text
    assert "127.0.0.1" not in text
    failed = [
        record for record in records(result) if record["event"] == "db.migration.failed"
    ]
    chain = cast(list[dict[str, object]], failed[0]["exception"])
    assert chain
    assert all(set(entry) <= {"type", "module", "frames"} for entry in chain)


def test_db_upgrade_without_a_command_prints_usage() -> None:
    result = run_kora(["db"], {})

    assert result.code == 2
    assert result.stdout == b""
    assert result.stderr_lines()[0].startswith("Usage: kora db")


def test_sqlite_files_are_private(tmp_path: Path) -> None:
    path = tmp_path / "private.db"
    environment = {"KORA_DATABASE_URL": sqlite_url(path)}

    result = upgrade(environment)
    modes_while_writing = asyncio.run(companion_modes_during_a_write(path))

    assert result.code == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(modes_while_writing) == [
        "private.db",
        "private.db-shm",
        "private.db-wal",
    ]
    assert all(mode == 0o600 for mode in modes_while_writing.values()), (
        modes_while_writing
    )


async def companion_modes_during_a_write(path: Path) -> dict[str, int]:
    database = Database(parse_database_url(sqlite_url(path)))
    try:
        async with database.transaction() as connection:
            await Seeder(connection).namespace("private")
            return {
                candidate.name: stat.S_IMODE(candidate.stat().st_mode)
                for candidate in path.parent.iterdir()
                if candidate.name.startswith(path.name)
            }
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_db_upgrade_partial_failure_is_content_free(
    empty_database_settings: DatabaseSettings,
    predecessor_db_upgrade: PredecessorDbUpgrade,
) -> None:
    database = Database(empty_database_settings)
    marker = "PRIVATE-ACCOUNTING-MARKER"
    try:
        async with legacy_preparation(database) as connection:
            await connection.run_sync(seed_predecessor)
            if database.dialect is Dialect.POSTGRESQL:
                await connection.exec_driver_sql(
                    "ALTER TABLE price_table ADD COLUMN version INTEGER"
                )
                await connection.exec_driver_sql(
                    "ALTER TABLE price_table ADD COLUMN normalization_version INTEGER"
                )
                await connection.execute(
                    text(
                        "UPDATE price_table SET version = 1, model = :marker "
                        "WHERE id = 'old-price'"
                    ),
                    {"marker": marker},
                )
                await connection.exec_driver_sql(
                    "ALTER TABLE price_table ADD CONSTRAINT "
                    f"ck_price_table_revision CHECK ({price_check()}) NOT VALID"
                )
            else:
                await connection.exec_driver_sql(
                    "CREATE TABLE pricing_blocker (price_id VARCHAR(26) "
                    "REFERENCES price_table(id))"
                )
                await connection.exec_driver_sql(
                    "INSERT INTO pricing_blocker VALUES ('old-price')"
                )
        await database.close()
        environment = {
            "KORA_DATABASE_URL": empty_database_settings.url.render_as_string(
                hide_password=False
            )
        }

        failed = await asyncio.to_thread(predecessor_db_upgrade, environment)
        database = Database(empty_database_settings)
        async with database.transaction() as connection:
            revision = await connection.run_sync(current_revision)
            if database.dialect is Dialect.POSTGRESQL:
                await connection.exec_driver_sql(
                    "UPDATE price_table SET version = NULL WHERE id = 'old-price'"
                )
            else:
                await connection.exec_driver_sql("DROP TABLE pricing_blocker")
        await database.close()
        recovered = await asyncio.to_thread(predecessor_db_upgrade, environment)

        assert revision == "0001"
        assert failed.code == 70
        assert failed.stdout == b""
        assert marker not in failed.stderr.decode()
        assert "db.migration.finished" not in events(failed)
        assert events(failed).count("db.transaction.failed") == 1
        assert events(failed).count("db.migration.failed") == 1
        assert recovered.code == 0
        assert recovered.stdout == b"run_event_metadata_0034\n"
        assert events(recovered).count("db.migration.finished") == 1
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_db_upgrade_index_failure_is_content_free_and_recoverable(
    empty_database_settings: DatabaseSettings,
    predecessor_db_upgrade: PredecessorDbUpgrade,
) -> None:
    marker = "PRIVATE-INDEX-SCOPE-213"
    index_name = "ix_price_table_namespace_effective"
    database = Database(empty_database_settings)
    try:
        if database.dialect is Dialect.POSTGRESQL:
            await retained_index_progress(empty_database_settings)
        async with legacy_preparation(database) as connection:
            if database.dialect is Dialect.SQLITE:
                await connection.run_sync(seed_predecessor)
                await connection.exec_driver_sql(
                    "CREATE UNIQUE INDEX ix_price_table_namespace_effective "
                    "ON namespace (name)"
                )
            await connection.execute(
                insert(namespace).values(
                    id=marker,
                    name=marker,
                    policy_revision=1,
                    policy={},
                    created_at=START,
                    updated_at=START,
                )
            )
            if database.dialect is Dialect.POSTGRESQL:
                await connection.execute(
                    price_table.update()
                    .where(price_table.c.id.in_(("old-duplicate", "old-later")))
                    .values(
                        version=1,
                        normalization_version=1,
                        model=None,
                        namespace_id=marker,
                        effective_from=START,
                        prices={},
                    )
                )
        await database.close()
        environment = {
            "KORA_DATABASE_URL": empty_database_settings.url.render_as_string(
                hide_password=False
            )
        }

        with pytest.raises(DBAPIError) as server_failure:
            await upgrade_database(empty_database_settings, target=RUN_EVENT_REVISION)
        server_details: list[str] = []
        cause: BaseException | None = server_failure.value
        while cause is not None:
            detail: object = getattr(cause, "detail", None)
            if isinstance(detail, str):
                server_details.append(detail)
            cause = cause.__cause__
        failed = await asyncio.to_thread(predecessor_db_upgrade, environment)
        database = Database(empty_database_settings)
        async with database.transaction() as connection:
            failed_revision = await connection.run_sync(current_revision)
            if database.dialect is Dialect.POSTGRESQL:
                invalid_index = await connection.scalar(
                    text(
                        "SELECT i.indisvalid FROM pg_class c JOIN pg_index i "
                        "ON i.indexrelid = c.oid WHERE c.relname = :name"
                    ),
                    {"name": index_name},
                )
                await connection.execute(
                    price_table.update()
                    .where(price_table.c.id == "old-later")
                    .values(effective_from=START + timedelta(days=1))
                )
            else:
                invalid_index = await connection.scalar(
                    text(
                        "SELECT tbl_name FROM sqlite_master WHERE type = 'index' "
                        "AND name = :name"
                    ),
                    {"name": index_name},
                )
                await connection.exec_driver_sql(
                    "DROP INDEX ix_price_table_namespace_effective"
                )
        await database.close()
        recovered = await asyncio.to_thread(predecessor_db_upgrade, environment)
        database = Database(empty_database_settings)
        async with database.transaction() as connection:
            recovered_revision = await connection.run_sync(current_revision)
            if database.dialect is Dialect.POSTGRESQL:
                valid_index = await connection.scalar(
                    text(
                        "SELECT i.indisvalid FROM pg_class c JOIN pg_index i "
                        "ON i.indexrelid = c.oid WHERE c.relname = :name"
                    ),
                    {"name": index_name},
                )
            else:
                valid_index = await connection.scalar(
                    text(
                        "SELECT tbl_name FROM sqlite_master WHERE type = 'index' "
                        "AND name = :name"
                    ),
                    {"name": index_name},
                )

        assert index_name in str(server_failure.value)
        if database.dialect is Dialect.POSTGRESQL:
            assert any(
                marker in detail and "is duplicated" in detail
                for detail in server_details
            )
            assert "CREATE UNIQUE INDEX CONCURRENTLY" in str(server_failure.value)
            assert invalid_index is False
            assert valid_index is True
        else:
            assert invalid_index == "namespace"
            assert valid_index == "price_table"
        assert failed_revision == "0001"
        assert failed.code == 70
        assert failed.stdout == b""
        assert events(failed).count("db.migration.failed") == 1
        assert events(failed).count("process.failed") == 1
        assert "db.migration.finished" not in events(failed)
        assert "process.stopped" == events(failed)[-1]
        failure_text = failed.stderr.decode()
        for forbidden in (marker, index_name, "CREATE UNIQUE INDEX", "DETAIL", "[SQL:"):
            assert forbidden not in failure_text
        migration_failure = next(
            record
            for record in records(failed)
            if record["event"] == "db.migration.failed"
        )
        chain = cast(list[dict[str, object]], migration_failure["exception"])
        assert chain
        assert all(set(entry) <= {"type", "module", "frames"} for entry in chain)
        assert recovered.code == 0
        assert recovered.stdout == b"run_event_metadata_0034\n"
        assert recovered_revision == "run_event_metadata_0034"
        assert events(recovered).count("db.migration.finished") == 1
    finally:
        await database.close()
