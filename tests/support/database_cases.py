import os
from typing import TypeVar

from sqlalchemy import text

from tests.support.databases import DatabaseKind, selected_databases

Case = TypeVar("Case")
SELECTED_DATABASES = selected_databases(os.environ)


def database_cases(
    *, sqlite: tuple[Case, ...], postgresql: tuple[Case, ...]
) -> list[tuple[DatabaseKind, Case]]:
    cases = {DatabaseKind.SQLITE: sqlite, DatabaseKind.POSTGRESQL: postgresql}
    return [(kind, case) for kind in SELECTED_DATABASES for case in cases[kind]]


RETAINED_INDEX_CASES = database_cases(
    sqlite=("absent",), postgresql=("invalid", "valid")
)
WRITER_MODES = database_cases(
    sqlite=("writable",), postgresql=("readonly", "repeatable")
)
WRITER_MODES_WITH_AUTOCOMMIT = database_cases(
    sqlite=("writable",), postgresql=("readonly", "repeatable", "autocommit")
)
WRITER_MODE_SQL = {
    "readonly": text("SET TRANSACTION READ ONLY"),
    "repeatable": text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"),
}
