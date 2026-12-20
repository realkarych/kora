from sqlalchemy import Connection, text

from kora.db.run_list_v1 import RUN_LIST_COLUMNS, RUN_LIST_INDEX
from kora.db.types import POSTGRESQL, SQLITE

_SQLITE = text("""
    SELECT NOT EXISTS (
        SELECT 1 FROM sqlite_temp_schema WHERE name COLLATE NOCASE = :name
    ) AND (
        SELECT CASE WHEN :previous THEN count(*) = 0
                    ELSE count(*) = 1 AND min(type = 'index' AND tbl_name = 'run'
                                             AND sql = :ddl) END
        FROM main.sqlite_schema WHERE name COLLATE NOCASE = :name
    )
    """).bindparams(
    name=RUN_LIST_INDEX,
    ddl=f"CREATE INDEX {RUN_LIST_INDEX} ON run ({', '.join(RUN_LIST_COLUMNS)})",
)
_POSTGRES_ABSENT = text("""
    SELECT pg_catalog.to_regclass(:name) IS NULL
       AND pg_catalog.to_regclass('run') IS NOT NULL
    """).bindparams(name=RUN_LIST_INDEX)
_POSTGRES_PRESENT = text("""
    SELECT EXISTS (
        SELECT 1 FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
        JOIN pg_catalog.pg_namespace ns ON ns.oid = t.relnamespace
        JOIN pg_catalog.pg_class rev
          ON rev.oid = pg_catalog.to_regclass('alembic_version')
        WHERE i.indexrelid = pg_catalog.to_regclass(:name)
          AND t.oid = pg_catalog.to_regclass('run')
          AND t.relkind = 'r' AND t.relpersistence = 'p'
          AND t.relnamespace = rev.relnamespace AND t.relowner = rev.relowner
          AND i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate
          AND NOT i.indisunique AND i.indpred IS NULL AND i.indexprs IS NULL
          AND pg_catalog.pg_get_indexdef(i.indexrelid) = pg_catalog.format(
              'CREATE INDEX %I ON %I.run USING btree (namespace_id, created_at, id)',
              CAST(:name AS text), ns.nspname
          )
    )
    """).bindparams(name=RUN_LIST_INDEX)


def run_list_available(connection: Connection, *, previous: bool = False) -> bool:
    """Check the namespace run index before or after migration."""
    if connection.dialect.name == SQLITE:
        return connection.scalar(_SQLITE, {"previous": previous}) == 1
    if connection.dialect.name == POSTGRESQL:
        statement = _POSTGRES_ABSENT if previous else _POSTGRES_PRESENT
        return connection.scalar(statement) is True
    return False
