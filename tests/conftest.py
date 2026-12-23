import itertools
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio

from kora.cel_eval.binding import Binding, load_binding
from kora.db.connection import Database, DatabaseSettings
from tests.support.ci_progress import progress
from tests.support.database_cases import SELECTED_DATABASES
from tests.support.databases import (
    EMPTY_TEMPLATE,
    RYUK_VARIABLE,
    TEMPLATE_DATABASE,
    DatabaseKind,
    PostgresServer,
    copy_sqlite_template,
    prepare_sqlite_template,
    sqlite_settings,
    start_postgres,
)

DATABASE_NUMBERS: Iterator[int] = itertools.count(1)


def pytest_report_header(config: pytest.Config) -> list[str]:
    names = ", ".join(kind.value for kind in SELECTED_DATABASES)
    return [f"kora test databases: {names}"]


@pytest.fixture(autouse=True)
def scaffold_progress(request: pytest.FixtureRequest) -> Iterator[None]:
    progress.mark("test", request.node.nodeid)
    yield
    progress.mark("cleanup")


@pytest.fixture(params=SELECTED_DATABASES)
def database_kind(request: pytest.FixtureRequest) -> DatabaseKind:
    kind: object = request.param
    assert isinstance(kind, DatabaseKind)
    return kind


@pytest.fixture(scope="session")
def core_wheel() -> Iterator[Path]:
    from tests.support.provider_tooling import (
        CoreWheelPhases,
        build_core_wheel,
        core_wheel_workspace,
    )

    with CoreWheelPhases() as phases, core_wheel_workspace() as output:
        yield build_core_wheel(output, phases=phases)


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[PostgresServer]:
    yield from start_postgres(os.environ.get(RYUK_VARIABLE))


@pytest.fixture(scope="session")
def sqlite_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return prepare_sqlite_template(tmp_path_factory.mktemp("sqlite-template"))


@pytest.fixture
def database_settings(
    database_kind: DatabaseKind,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    sqlite_template: Path,
) -> Iterator[DatabaseSettings]:
    if database_kind is DatabaseKind.SQLITE:
        progress.mark("sqlite-copy")
        yield copy_sqlite_template(sqlite_template, tmp_path / "kora.db")
        return
    server: PostgresServer = request.getfixturevalue("postgres_server")
    name = f"kora_test_{os.getpid()}_{next(DATABASE_NUMBERS)}"
    progress.mark("postgres-create")
    server.create_database(name, TEMPLATE_DATABASE)
    try:
        yield server.settings_for(name)
    finally:
        progress.mark("postgres-drop")
        server.drop_database(name)


@pytest.fixture
def empty_database_settings(
    database_kind: DatabaseKind, request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[DatabaseSettings]:
    if database_kind is DatabaseKind.SQLITE:
        yield sqlite_settings(tmp_path / "empty.db")
        return
    server: PostgresServer = request.getfixturevalue("postgres_server")
    name = f"kora_empty_{os.getpid()}_{next(DATABASE_NUMBERS)}"
    progress.mark("postgres-create")
    server.create_database(name, EMPTY_TEMPLATE)
    try:
        yield server.settings_for(name)
    finally:
        progress.mark("postgres-drop")
        server.drop_database(name)


@pytest_asyncio.fixture
async def database(database_settings: DatabaseSettings) -> AsyncIterator[Database]:
    created = Database(database_settings)
    try:
        progress.mark("database-ready")
        yield created
    finally:
        progress.mark("database-close")
        await created.close()


@pytest.fixture(scope="session")
def cel_binding() -> Binding:
    return load_binding()
