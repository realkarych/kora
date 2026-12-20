from sqlalchemy import Connection, text
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateTable

from kora.db.tables import graph_default
from kora.db.types import SQLITE

_SQLITE = text("""
    SELECT count(*) = 1 AND max(type = 'table' AND sql = :ddl)
        AND NOT EXISTS (
            SELECT 1 FROM sqlite_temp_schema
            WHERE tbl_name = 'graph_default' COLLATE NOCASE
        )
    FROM main.sqlite_schema
    WHERE tbl_name = 'graph_default' COLLATE NOCASE AND sql IS NOT NULL
    """).bindparams(
    ddl=str(CreateTable(graph_default).compile(dialect=sqlite_dialect())).strip()
)
_POSTGRES = text("""
    SELECT d.relkind = 'r' AND d.relpersistence = 'p'
        AND NOT d.relrowsecurity AND NOT d.relforcerowsecurity AND NOT d.relhasrules
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_trigger g WHERE g.tgrelid = d.oid
            AND NOT g.tgisinternal
        )
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_inherits
            WHERE d.oid IN (inhparent, inhrelid)
        )
        AND ARRAY(
            SELECT CASE WHEN attnotnull AND NOT attisdropped AND NOT atthasdef
                        AND attidentity = '' AND attgenerated = ''
                        AND attcollation = CASE WHEN attnum = 1
                            THEN pg_catalog.to_regcollation('pg_catalog."C"')::oid
                            ELSE 0::oid END
                   THEN attname || ':' || pg_catalog.format_type(atttypid, atttypmod)
                   END
            FROM pg_catalog.pg_attribute WHERE attrelid = d.oid AND attnum > 0
            ORDER BY attnum
        ) = ARRAY['graph_id:character varying(26)', 'number:integer',
                  'created_at:timestamp with time zone',
                  'updated_at:timestamp with time zone']
        AND ARRAY(
            SELECT CASE WHEN convalidated AND NOT condeferrable
                THEN pg_catalog.pg_get_constraintdef(oid, true) END
            FROM pg_catalog.pg_constraint WHERE conrelid = d.oid AND contype <> 'n'
            ORDER BY contype
        ) = ARRAY[
            'FOREIGN KEY (graph_id, number) REFERENCES graph_version(graph_id, number)',
            'PRIMARY KEY (graph_id)'
        ]
    FROM pg_catalog.pg_class d JOIN pg_catalog.pg_class revision
        ON revision.oid = pg_catalog.to_regclass('alembic_version')
        AND d.relnamespace = revision.relnamespace AND d.relowner = revision.relowner
    WHERE d.oid = pg_catalog.to_regclass('graph_default')
    """)


def graph_default_matches(connection: Connection) -> bool:
    statement = _SQLITE if connection.dialect.name == SQLITE else _POSTGRES
    return connection.scalar(statement) == 1


async def graph_default_available(connection: AsyncConnection) -> bool:
    return await connection.run_sync(graph_default_matches)
