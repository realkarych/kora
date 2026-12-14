from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass

from sqlalchemy import Connection, bindparam, text
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.engine.interfaces import DBAPIConnection, DBAPICursor
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.pool.base import ConnectionPoolEntry
from sqlalchemy.schema import CreateTable

from kora.db.first_claim_catalog_v1 import CATALOG_TABLE_NAMES
from kora.db.run_event_position_schema import SQLITE_DDL, SQLITE_SHAPE
from kora.db.tables import first_claim_catalog_tables

CATALOG_PROOF = "first_claim_catalog_schema"
MAIN_COOKIE = text("PRAGMA main.schema_version")
TEMP_COOKIE = text("PRAGMA temp.schema_version")
SQLITE_DEFINITIONS: tuple[str, ...] = tuple(
    str(CreateTable(table).compile(dialect=dialect())).lstrip()
    for table in first_claim_catalog_tables
)
SQLITE_SCHEMA_QUERY = text("""
    WITH expected(name, ddl) AS (VALUES (:v0, :v1), (:v2, :v3),
                                      (:v4, :v5), (:v6, :v7)),
    owned AS (
        SELECT type, name, sql FROM main.sqlite_schema
        WHERE name COLLATE NOCASE IN (SELECT name FROM expected)
           OR (tbl_name COLLATE NOCASE IN (SELECT name FROM expected)
               AND type IN ('index', 'trigger') AND sql IS NOT NULL)
    )
    SELECT count(owned.name), coalesce(sum(owned.type = 'table' AND owned.sql =
        (SELECT expected.ddl FROM expected WHERE expected.name = owned.name)), 0),
        EXISTS (
            SELECT 1 FROM sqlite_temp_schema
            WHERE name COLLATE NOCASE IN (SELECT name FROM expected)
               OR (type = 'trigger'
                   AND tbl_name COLLATE NOCASE IN (SELECT name FROM expected))
        )
    FROM owned
    """)
POSITION_SCAN = str(SQLITE_SHAPE.compile(dialect=dialect()))
SQLITE_SCAN = str(SQLITE_SCHEMA_QUERY.compile(dialect=dialect()))
SQLITE_SCAN_PARAMETERS: tuple[str, ...] = tuple(
    value
    for pair in zip(CATALOG_TABLE_NAMES, SQLITE_DEFINITIONS, strict=True)
    for value in pair
)
POSTGRES_ABSENCE = text("""
    SELECT NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class AS owned
        JOIN pg_catalog.pg_class AS revision
          ON revision.oid = pg_catalog.to_regclass('alembic_version')
        WHERE owned.relname IN :names
          AND (owned.relnamespace = revision.relnamespace
               OR pg_catalog.pg_table_is_visible(owned.oid))
    )
    """).bindparams(bindparam("names", expanding=True, value=CATALOG_TABLE_NAMES))


@dataclass(frozen=True)
class SqliteCatalogMain:
    device: int
    inode: int
    owner: int


@dataclass(frozen=True)
class CatalogShape:
    main: SqliteCatalogMain
    absent: bool
    exact: bool
    positions_exact: bool
    main_cookie: int


@dataclass
class SqliteCatalogAcquisition:
    shape: CatalogShape | None = None


def _read_schema_cookie(cursor: DBAPICursor) -> int:
    row = cursor.fetchone()
    if row is None or type(row[0]) is not int:
        raise RuntimeError("SQLite schema version is unavailable")
    return row[0]


def capture_sqlite_catalog(
    connection: DBAPIConnection,
    record: ConnectionPoolEntry,
    acquisition: SqliteCatalogAcquisition,
    main: SqliteCatalogMain,
    require_live: Callable[[], None] | None = None,
) -> None:
    observed = None
    with closing(connection.cursor()) as cursor:

        def execute(statement: str, parameters: tuple[str, ...] = ()) -> None:
            if require_live is not None:
                require_live()
            cursor.execute(statement, parameters)

        execute("BEGIN")
        try:
            execute(MAIN_COOKIE.text)
            cookie = _read_schema_cookie(cursor)
            execute(TEMP_COOKIE.text)
            temp = _read_schema_cookie(cursor)
            if acquisition.shape is None and temp == 0:
                execute(SQLITE_SCAN, SQLITE_SCAN_PARAMETERS)
                row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("SQLite catalog schema is unavailable")
                count = len(CATALOG_TABLE_NAMES)
                exact = row == (count, count, 0)
                positions_exact = exact
                if exact:
                    for name, ddl in SQLITE_DDL.items():
                        execute(POSITION_SCAN, (ddl, name, name, name, name))
                        if cursor.fetchone() != (1,):
                            positions_exact = False
                            break
                observed = CatalogShape(
                    main=main,
                    absent=row == (0, 0, 0),
                    exact=exact,
                    positions_exact=positions_exact,
                    main_cookie=cookie,
                )
        finally:
            cursor.execute("ROLLBACK")
    if require_live is not None:
        require_live()
    if acquisition.shape is None:
        acquisition.shape = observed
    active = acquisition.shape
    if (
        active is not None
        and active.main == main
        and active.main_cookie == cookie
        and temp == 0
    ):
        record.info[CATALOG_PROOF] = active


def sqlite_catalog_schema_exact(connection: Connection) -> bool:
    count = len(CATALOG_TABLE_NAMES)
    parameters = {f"v{i}": value for i, value in enumerate(SQLITE_SCAN_PARAMETERS)}
    with connection.execute(SQLITE_SCHEMA_QUERY, parameters) as result:
        row = result.one_or_none()
    return row is not None and tuple(row) == (count, count, 0)


async def sqlite_catalog_matches(
    connection: AsyncConnection, *, expected: bool, positioned: bool
) -> bool:
    proof = connection.info.get(CATALOG_PROOF)
    if not isinstance(proof, CatalogShape) or not (
        proof.exact if expected else proof.absent
    ):
        return False
    if positioned and not proof.positions_exact:
        return False
    main = await connection.execute(MAIN_COOKIE)
    temp = await connection.execute(TEMP_COOKIE)
    return main.scalar_one() == proof.main_cookie and temp.scalar_one() == 0


async def postgres_catalog_absent(connection: AsyncConnection) -> bool:
    return await connection.scalar(POSTGRES_ABSENCE) is True
