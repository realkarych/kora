from sqlalchemy import Connection, bindparam, text
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from kora.db.tables import trigger_binding
from kora.db.types import POSTGRESQL, SQLITE
from kora.db.webhook_binding_v1 import WEBHOOK_NAME_INDEX

_TABLE = str(CreateTable(trigger_binding).compile(dialect=sqlite_dialect())).strip()
_INDEXES = {
    index.name: str(CreateIndex(index).compile(dialect=sqlite_dialect())).strip()
    for index in trigger_binding.indexes
    if index.name is not None
}
_SQLITE = text("""
    WITH expected(name, ddl) AS :definitions,
    owned AS (
        SELECT name, sql FROM main.sqlite_schema
        WHERE tbl_name = 'trigger_binding' COLLATE NOCASE AND sql IS NOT NULL
    )
    SELECT count(*) = (SELECT count(*) FROM expected)
        AND count(*) = sum(sql = (SELECT ddl FROM expected WHERE name = owned.name))
        AND NOT EXISTS (
            SELECT 1 FROM sqlite_temp_schema
            WHERE tbl_name = 'trigger_binding' COLLATE NOCASE
               OR name COLLATE NOCASE IN (SELECT name FROM expected)
        )
    FROM owned
    """).bindparams(bindparam("definitions", expanding=True))
_POSTGRES_COLUMNS = (
    "id:character varying(26):0",
    "graph_id:character varying(26):0",
    "kind:character varying(255):0",
    "spec:jsonb:0",
    "next_fire_at:timestamp with time zone:1",
    "last_fired_key:character varying(255):1",
    "binding_revision:integer:0",
    "observation:jsonb:1",
    "evaluation_error:jsonb:1",
    "created_at:timestamp with time zone:0",
    "updated_at:timestamp with time zone:0",
    "webhook_name:character varying(64):1",
)
_POSTGRES = text("""
    SELECT b.relkind = 'r' AND b.relpersistence = 'p'
        AND NOT b.relrowsecurity AND NOT b.relforcerowsecurity AND NOT b.relhasrules
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_trigger
            WHERE tgrelid = b.oid AND NOT tgisinternal
        )
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_inherits WHERE b.oid IN (inhparent, inhrelid)
        )
        AND ARRAY(
            SELECT CASE WHEN NOT attisdropped AND NOT atthasdef
                         AND attidentity = '' AND attgenerated = ''
                         AND attcollation = CASE WHEN atttypid = 'varchar'::regtype
                            THEN pg_catalog.to_regcollation('pg_catalog."C"')::oid
                            ELSE 0::oid END
                   THEN attname || ':' || pg_catalog.format_type(atttypid, atttypmod)
                        || ':' || CASE WHEN attnotnull THEN '0' ELSE '1' END END
            FROM pg_catalog.pg_attribute WHERE attrelid = b.oid AND attnum > 0
            ORDER BY attnum
        ) = CAST(:columns AS text[])
        AND ARRAY(
            SELECT CASE WHEN convalidated AND NOT condeferrable
                         AND (contype <> 'f'
                              OR confrelid = pg_catalog.to_regclass('graph'))
                   THEN conname || ':' || pg_catalog.pg_get_constraintdef(oid, true) END
            FROM pg_catalog.pg_constraint WHERE conrelid = b.oid AND contype <> 'n'
            ORDER BY contype
        ) = ARRAY[
            'fk_trigger_binding_graph_id_graph:FOREIGN KEY (graph_id) '
            'REFERENCES graph(id)',
            'pk_trigger_binding:PRIMARY KEY (id)'
        ]
        AND ARRAY(
            SELECT CASE WHEN indisvalid AND indisready AND indislive AND indimmediate
                   THEN pg_catalog.pg_get_indexdef(indexrelid) END
            FROM pg_catalog.pg_index JOIN pg_catalog.pg_class i ON i.oid = indexrelid
            WHERE indrelid = b.oid ORDER BY i.relname COLLATE "C"
        ) = ARRAY[
            pg_catalog.format('CREATE INDEX ix_trigger_binding_next_fire_at ON '
                              '%I.trigger_binding USING btree (next_fire_at)',
                              n.nspname)
        ] || CASE WHEN :previous THEN ARRAY[]::text[] ELSE ARRAY[
            pg_catalog.format('CREATE UNIQUE INDEX ix_trigger_binding_webhook_name ON '
                              '%I.trigger_binding USING btree (graph_id, webhook_name)',
                              n.nspname)
        ] END || ARRAY[
            pg_catalog.format('CREATE UNIQUE INDEX pk_trigger_binding ON '
                              '%I.trigger_binding USING btree (id)', n.nspname)
        ]
    FROM pg_catalog.pg_class b JOIN pg_catalog.pg_class revision
        ON revision.oid = pg_catalog.to_regclass('alembic_version')
        AND b.relnamespace = revision.relnamespace AND b.relowner = revision.relowner
    JOIN pg_catalog.pg_namespace n ON n.oid = b.relnamespace
    WHERE b.oid = pg_catalog.to_regclass('trigger_binding')
    """)


def webhook_binding_available(
    connection: Connection, *, previous: bool = False
) -> bool:
    if connection.dialect.name == SQLITE:
        table = _TABLE.replace(", \n\twebhook_name", ", webhook_name")
        definitions = {"trigger_binding": table, **_INDEXES}
        if previous:
            definitions["trigger_binding"] = table.replace(
                ", webhook_name VARCHAR(64)", ""
            )
            del definitions[WEBHOOK_NAME_INDEX]
        return (
            connection.scalar(_SQLITE, {"definitions": tuple(definitions.items())}) == 1
        )
    if connection.dialect.name == POSTGRESQL:
        columns = _POSTGRES_COLUMNS[:-1] if previous else _POSTGRES_COLUMNS
        return (
            connection.scalar(_POSTGRES, {"columns": columns, "previous": previous})
            is True
        )
    return False
