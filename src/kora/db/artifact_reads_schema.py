from sqlalchemy import Connection, Index, bindparam, text
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.schema import CreateIndex

from kora.db.artifact_reads_v1 import (
    ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
    ARTIFACT_READS_INDEXES,
    ARTIFACT_RUN_STATUS_INDEX,
)
from kora.db.tables import artifact_lineage, artifact_version
from kora.db.types import POSTGRESQL, SQLITE

_INDEX_OBJECTS: dict[str, Index] = {
    str(index.name): index
    for table in (artifact_version, artifact_lineage)
    for index in table.indexes
    if index.name in {ARTIFACT_RUN_STATUS_INDEX, ARTIFACT_LINEAGE_DOWNSTREAM_INDEX}
}
_SQLITE_DDL = tuple(
    (
        name,
        table_name,
        str(
            CreateIndex(_INDEX_OBJECTS[name]).compile(dialect=sqlite_dialect())
        ).strip(),
    )
    for name, table_name, _ in ARTIFACT_READS_INDEXES
)
_SQLITE_PRESENT = text("""
    WITH expected(name, tbl_name, ddl) AS :definitions,
    owned AS (
        SELECT name, tbl_name, sql FROM main.sqlite_schema
        WHERE type = 'index'
          AND name COLLATE NOCASE IN (SELECT name FROM expected)
    )
    SELECT count(*) = (SELECT count(*) FROM expected)
        AND count(*) = sum(
            sql = (SELECT ddl FROM expected WHERE name = owned.name)
            AND tbl_name = (SELECT tbl_name FROM expected WHERE name = owned.name)
        )
        AND NOT EXISTS (
            SELECT 1 FROM sqlite_temp_schema
            WHERE name COLLATE NOCASE IN (SELECT name FROM expected)
        )
    FROM owned
    """).bindparams(bindparam("definitions", expanding=True, value=_SQLITE_DDL))
_SQLITE_ABSENT = text("""
    SELECT NOT EXISTS (
        SELECT 1 FROM main.sqlite_schema
        WHERE name COLLATE NOCASE IN :names
    ) AND NOT EXISTS (
        SELECT 1 FROM sqlite_temp_schema
        WHERE name COLLATE NOCASE IN :names
    )
    """).bindparams(
    bindparam(
        "names",
        expanding=True,
        value=tuple(name for name, _, _ in ARTIFACT_READS_INDEXES),
    )
)
_POSTGRES_PRESENT = text("""
    WITH expected(index_name, table_name, columns) AS (
        VALUES
            (
                :run_index,
                'artifact_version',
                'run_id, status, id'
            ),
            (
                :lineage_index,
                'artifact_lineage',
                'consumed_artifact_version_id, input_name, artifact_version_id'
            )
    )
    SELECT count(*) = 2 AND bool_and(
        t.relkind = 'r' AND t.relpersistence = 'p'
        AND t.relnamespace = rev.relnamespace AND t.relowner = rev.relowner
        AND i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate
        AND NOT i.indisunique AND i.indpred IS NULL AND i.indexprs IS NULL
        AND pg_catalog.pg_get_indexdef(i.indexrelid) = pg_catalog.format(
            'CREATE INDEX %I ON %I.%I USING btree (%s)',
            expected.index_name, ns.nspname, expected.table_name, expected.columns
        )
    )
    FROM expected
    JOIN pg_catalog.pg_class rev ON rev.oid = pg_catalog.to_regclass('alembic_version')
    JOIN pg_catalog.pg_class idx
      ON idx.oid = pg_catalog.to_regclass(expected.index_name)
    JOIN pg_catalog.pg_index i ON i.indexrelid = idx.oid
    JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
    JOIN pg_catalog.pg_namespace ns ON ns.oid = t.relnamespace
    """).bindparams(
    run_index=ARTIFACT_RUN_STATUS_INDEX,
    lineage_index=ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
)
_POSTGRES_ABSENT = text("""
    SELECT pg_catalog.to_regclass(:run_index) IS NULL
       AND pg_catalog.to_regclass(:lineage_index) IS NULL
       AND pg_catalog.to_regclass('artifact_version') IS NOT NULL
       AND pg_catalog.to_regclass('artifact_lineage') IS NOT NULL
    """).bindparams(
    run_index=ARTIFACT_RUN_STATUS_INDEX,
    lineage_index=ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
)


def artifact_reads_available(connection: Connection, *, previous: bool = False) -> bool:
    """Return whether artifact and lineage read indexes match the expected state."""
    if connection.dialect.name == SQLITE:
        statement = _SQLITE_ABSENT if previous else _SQLITE_PRESENT
        return connection.scalar(statement) == 1
    if connection.dialect.name == POSTGRESQL:
        statement = _POSTGRES_ABSENT if previous else _POSTGRES_PRESENT
        return connection.scalar(statement) is True
    return False
