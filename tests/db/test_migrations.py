import ast
import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypeAlias, cast

import pytest
from alembic.autogenerate.api import AutogenContext, render_python_code
from alembic.config import Config
from alembic.operations.ops import CreateTableOp, UpgradeOps
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Connection, MetaData, Table, inspect, select, text
from sqlalchemy.exc import DBAPIError

from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.first_claim_catalog_v1 import CATALOG_TABLE_NAMES
from kora.db.migrations import (
    current_revision,
    schema_differences,
    upgrade_database,
    upgrade_to_head,
)
from kora.db.migrations import environment as environment_module
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.db.tables import metadata
from kora.db.types import OutcomePayloadText
from kora.db.usage_source import UsageSourceText
from tests.support.warning_filters import expression_index_warnings_ignored

HEAD_REVISION: str = STATE_ROTATION_REVISION
FRESH_MIGRATION_STEPS: int = 50


def differences_ignoring_expression_indexes(connection: Connection) -> list[str]:
    with expression_index_warnings_ignored():
        return list(schema_differences(connection))


def server_defaults(connection: Connection) -> list[tuple[str, str]]:
    inspector = inspect(connection)
    found: list[tuple[str, str]] = []
    for table_name in inspector.get_table_names():
        for column in inspector.get_columns(table_name):
            if column.get("default") is not None:
                found.append((table_name, str(column["name"])))
    return found


@pytest.mark.asyncio
async def test_migration_reaches_head_and_matches_the_tables(
    empty_database_settings: DatabaseSettings,
) -> None:
    report = await upgrade_database(empty_database_settings)

    database = Database(empty_database_settings)
    try:
        async with database.read_transaction() as connection:
            revision = await connection.run_sync(current_revision)
            differences = await connection.run_sync(
                differences_ignoring_expression_indexes
            )
            table_names = await connection.run_sync(
                lambda sync: inspect(sync).get_table_names()
            )
    finally:
        await database.close()
    rerun = await upgrade_database(empty_database_settings)

    assert (report.from_revision, report.to_revision, report.steps) == (
        None,
        HEAD_REVISION,
        FRESH_MIGRATION_STEPS,
    )
    assert (rerun.from_revision, rerun.to_revision, rerun.steps) == (
        HEAD_REVISION,
        HEAD_REVISION,
        0,
    )
    assert revision == HEAD_REVISION
    assert differences == []
    expected_tables = set(metadata.tables)
    if database.dialect is Dialect.POSTGRESQL:
        assert not set(CATALOG_TABLE_NAMES).intersection(table_names)
        expected_tables.difference_update(CATALOG_TABLE_NAMES)
    assert expected_tables <= set(table_names)


@pytest.mark.asyncio
async def test_server_defaults_match_cursor_writer_compatibility(
    database: Database,
) -> None:
    async with database.read_transaction() as connection:
        defaults = await connection.run_sync(server_defaults)

    assert defaults == [("worker", "claim_cursor_generation")]


@pytest.mark.asyncio
async def test_migration_lock_wait_is_bounded(database: Database) -> None:
    if database.dialect is not Dialect.POSTGRESQL:
        async with database.transaction() as connection:
            report = await connection.run_sync(upgrade_to_head)
        assert report.steps == 0
        return
    async with database.transaction() as holder:
        await holder.execute(
            text("LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE")
        )
        locked_run = asyncio.create_task(run_upgrade(database))

        with pytest.raises(DBAPIError, match="lock timeout"):
            await locked_run

    async with database.transaction() as connection:
        report = await connection.run_sync(upgrade_to_head)
        revision = (
            await connection.execute(
                select(text("version_num")).select_from(text("alembic_version"))
            )
        ).scalar_one()

    assert report.steps == 0
    assert revision == HEAD_REVISION


async def run_upgrade(database: Database) -> None:
    async with database.transaction() as connection:
        await connection.run_sync(upgrade_to_head)


def test_script_template_renders_without_comments(tmp_path: Path) -> None:
    source = Path(environment_module.__file__).resolve().parent
    scripts = tmp_path / "migrations"
    shutil.copytree(source, scripts, ignore=shutil.ignore_patterns("__pycache__"))
    config = Config()
    config.set_main_option("script_location", str(scripts))
    config.set_main_option("prepend_sys_path", "")

    script = ScriptDirectory.from_config(config).generate_revision(
        "template_probe", "template probe", head=HEAD_REVISION
    )

    assert script is not None
    rendered = Path(script.path).read_text(encoding="utf-8")
    tree = ast.parse(rendered)
    assert not any(line.lstrip().startswith("#") for line in rendered.splitlines())
    assert ast.get_docstring(tree) is None
    assert "def upgrade() -> None:" in rendered
    assert f"down_revision: str | None = {HEAD_REVISION!r}" in rendered


RenderItem: TypeAlias = Callable[[str, object, AutogenContext], str | Literal[False]]


def render_custom_types_probe(connection: Connection) -> tuple[str, frozenset[str]]:
    config = environment_module.alembic_config(connection)
    script = ScriptDirectory.from_config(config)
    results: list[tuple[str, frozenset[str]]] = []

    def inspect_rendering(
        revision: object, migration_context: MigrationContext
    ) -> tuple[()]:
        configured: object = migration_context.opts["render_item"]
        if not callable(configured):
            raise TypeError("the migration renderer is unavailable")
        renderer = cast(RenderItem, configured)
        contexts: list[AutogenContext] = []

        def observe_rendering(
            type_: str, value: object, autogen: AutogenContext
        ) -> str | Literal[False]:
            contexts.append(autogen)
            return renderer(type_, value, autogen)

        table = Table(
            "custom_types_render_probe",
            MetaData(),
            Column("payload", OutcomePayloadText()),
            Column("source", UsageSourceText()),
        )
        code = render_python_code(
            UpgradeOps([CreateTableOp.from_table(table)]),
            render_item=observe_rendering,
            migration_context=MigrationContext.configure(connection),
        )
        imports = frozenset(item for context in contexts for item in context.imports)
        results.append((code, imports))
        return ()

    with EnvironmentContext(config, script, fn=inspect_rendering):
        script.run_env()
    return results[0]


@pytest.mark.asyncio
async def test_generated_custom_types_have_their_constructors_and_imports(
    database: Database,
) -> None:
    async with database.migration_connection() as connection:
        rendered, imports = await connection.run_sync(render_custom_types_probe)

    assert "kora.db.types.OutcomePayloadText()" in rendered
    assert "import kora.db.types" in imports
    assert "kora.db.usage_source.UsageSourceText()" in rendered
    assert "import kora.db.usage_source" in imports
