from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import dialect as postgres_dialect
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateIndex, CreateTable

from kora.db.artifact_reads_v1 import ARTIFACT_READS_REVISION
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.first_claim_basis import claim_basis_revision, first_claim_basis_available
from kora.db.graph_default_v1 import GRAPH_DEFAULT_REVISION
from kora.db.run_list_v1 import RUN_LIST_REVISION
from kora.db.tables import metadata
from kora.db.team_authorization_v1 import (
    TABLES,
    TEAM_AUTHORIZATION_REVISION,
    TEAM_OWNER_INDEX,
)
from kora.db.types import POSTGRESQL, SQLITE
from kora.db.webhook_binding_v1 import WEBHOOK_BINDING_REVISION

_NAMES = tuple(name for name, _ in TABLES)
_TABLES = tuple(metadata.tables[name] for name in _NAMES)
_SQLITE_DDL = {
    table.name: str(CreateTable(table).compile(dialect=sqlite_dialect())).strip()
    for table in _TABLES
}
_SQLITE_DDL.update(
    {
        index.name: str(CreateIndex(index).compile(dialect=sqlite_dialect())).strip()
        for table in _TABLES
        for index in table.indexes
        if index.name is not None
    }
)
_SQLITE_SHAPE = text("""
    WITH expected(name, ddl) AS :definitions,
    owned AS (
        SELECT name, sql FROM main.sqlite_schema
        WHERE name COLLATE NOCASE IN (SELECT name FROM expected)
           OR (tbl_name COLLATE NOCASE IN (SELECT name FROM expected)
               AND sql IS NOT NULL)
    )
    SELECT count(*), coalesce(sum(sql =
        (SELECT ddl FROM expected WHERE expected.name = owned.name)), 0),
        EXISTS (
            SELECT 1 FROM sqlite_temp_schema
            WHERE name COLLATE NOCASE IN (SELECT name FROM expected)
               OR name = 'alembic_version' COLLATE NOCASE
               OR tbl_name COLLATE NOCASE IN (SELECT name FROM expected)
        )
    FROM owned
    """).bindparams(
    bindparam("definitions", expanding=True, value=tuple(_SQLITE_DDL.items()))
)

_POSTGRES_COLUMNS = tuple(
    f"{table.name}.{column.name}:{kind}:{int(column.nullable is True)}"
    for table in sorted(_TABLES, key=lambda item: item.name)
    for column in table.columns
    for kind in (
        column.type.compile(dialect=postgres_dialect())
        .split(" COLLATE")[0]
        .lower()
        .replace("varchar", "character varying"),
    )
)
_POSTGRES_CONSTRAINTS = (
    "ck_graph_account_revision_revision_domain:CHECK (revision >= 1 AND revision "
    "<= 2147483647)",
    "ck_run_account_revision_domain:CHECK (revision >= 1 AND revision <= 2147483647)",
    "ck_team_identity_id_domain:CHECK (octet_length(id::text) = 26 AND id::text !~"
    " '[^0123456789ABCDEFGHJKMNPQRSTVWXYZ]'::text AND substr(id::text, 1, 1) ~ "
    "'[0-7]'::text)",
    "ck_team_identity_issuer_domain:CHECK (octet_length(issuer::text) >= 1 AND "
    "octet_length(issuer::text) <= 2048 AND issuer::text !~ '[^!-~]'::text)",
    "ck_team_identity_subject_domain:CHECK (octet_length(subject::text) >= 1 AND "
    "octet_length(subject::text) <= 255 AND length(subject::text) = "
    "octet_length(subject::text))",
    "ck_team_token_digest_domain:CHECK (octet_length(digest::text) = 64 AND "
    "digest::text !~ '[^0-9a-f]'::text)",
    "ck_team_token_id_domain:CHECK (octet_length(id::text) = 26 AND id::text !~ "
    "'[^0123456789ABCDEFGHJKMNPQRSTVWXYZ]'::text AND substr(id::text, 1, 1) ~ "
    "'[0-7]'::text)",
    "ck_team_token_purpose:CHECK (purpose::text = ANY (ARRAY['cli'::character "
    "varying, 'mcp'::character varying]::text[]))",
    "fk_graph_account_revision_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES "
    "graph(id)",
    "fk_run_account_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES graph(id)",
    "fk_run_account_graph_id_graph_account_revision:FOREIGN KEY (graph_id, "
    "revision) REFERENCES graph_account_revision(graph_id, revision)",
    "fk_run_account_run_id_run:FOREIGN KEY (run_id) REFERENCES run(id)",
    "fk_team_membership_namespace_id_namespace:FOREIGN KEY (namespace_id) "
    "REFERENCES namespace(id)",
    "fk_team_membership_owner_id_team_identity:FOREIGN KEY (owner_id) REFERENCES "
    "team_identity(id)",
    "fk_team_token_owner_id_team_identity:FOREIGN KEY (owner_id) REFERENCES "
    "team_identity(id)",
    "pk_graph_account_revision:PRIMARY KEY (graph_id, revision)",
    "pk_run_account:PRIMARY KEY (run_id)",
    "pk_team_identity:PRIMARY KEY (id)",
    "pk_team_membership:PRIMARY KEY (owner_id, namespace_id)",
    "pk_team_token:PRIMARY KEY (id)",
    "uq_team_identity_issuer_subject:UNIQUE (issuer, subject)",
    "uq_team_token_digest:UNIQUE (digest)",
)

_POSTGRES_SHAPE = text("""
    WITH revision AS (
        SELECT relnamespace, relowner FROM pg_catalog.pg_class
        WHERE oid = pg_catalog.to_regclass('alembic_version')
          AND relkind = 'r' AND relpersistence = 'p'
    ), owned AS (
        SELECT obj.*, rev.relnamespace AS expected_schema,
               rev.relowner AS expected_owner
        FROM pg_catalog.pg_class obj CROSS JOIN revision rev
        WHERE obj.relname IN :names
          AND (obj.relnamespace = rev.relnamespace
               OR pg_catalog.pg_table_is_visible(obj.oid))
    ), teams AS (
        SELECT * FROM owned WHERE relname <> :owner_index
    )
    SELECT
        EXISTS (SELECT 1 FROM revision) AND NOT EXISTS (SELECT 1 FROM owned),
        (SELECT count(*) = 6 AND bool_and(
            relnamespace = expected_schema AND relowner = expected_owner
            AND pg_catalog.pg_table_is_visible(oid) AND relpersistence = 'p'
            AND relkind = CASE WHEN relname = :owner_index THEN 'i' ELSE 'r' END
            AND NOT relrowsecurity AND NOT relforcerowsecurity AND NOT relhasrules
        ) FROM owned)
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_inherits i JOIN teams t
              ON t.oid IN (i.inhparent, i.inhrelid)
        )
        AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_trigger g JOIN teams t ON t.oid = g.tgrelid
            WHERE NOT g.tgisinternal
        )
        AND ARRAY(
            SELECT CASE WHEN NOT a.attisdropped AND NOT a.atthasdef
                       AND a.attidentity = '' AND a.attgenerated = ''
                       AND a.attcollation = CASE WHEN a.atttypid = 'varchar'::regtype
                           THEN pg_catalog.to_regcollation('pg_catalog."C"')::oid
                           ELSE 0::oid END
                    THEN t.relname || '.' || a.attname || ':' ||
                         pg_catalog.format_type(a.atttypid, a.atttypmod) || ':' ||
                         CASE WHEN a.attnotnull THEN '0' ELSE '1' END END
            FROM pg_catalog.pg_attribute a JOIN teams t ON t.oid = a.attrelid
            WHERE a.attnum > 0 ORDER BY t.relname COLLATE "C", a.attnum
        ) = CAST(:columns AS text[])
        AND ARRAY(
            SELECT CASE WHEN c.convalidated AND NOT c.condeferrable
                       AND (c.contype <> 'f' OR c.confrelid IN (
                           SELECT oid FROM pg_catalog.pg_class
                           WHERE relnamespace = t.relnamespace))
                    THEN c.conname || ':' ||
                         pg_catalog.pg_get_constraintdef(c.oid, true)
                    END
            FROM pg_catalog.pg_constraint c JOIN teams t ON t.oid = c.conrelid
            WHERE c.contype <> 'n' ORDER BY c.conname COLLATE "C"
        ) = CAST(:constraints AS text[])
        AND (SELECT count(*) = 8 AND count(*) FILTER (
            WHERE i.indexrelid = pg_catalog.to_regclass(:owner_index)
        ) = 1 AND bool_and(
            i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate
            AND i.indpred IS NULL AND i.indexprs IS NULL
            AND CASE WHEN i.indexrelid = pg_catalog.to_regclass(:owner_index)
                THEN pg_catalog.pg_get_indexdef(i.indexrelid) = pg_catalog.format(
                    'CREATE INDEX %I ON %I.team_token USING btree (owner_id)',
                    CAST(:owner_index AS text), ns.nspname)
                ELSE i.indisunique END
        ) FROM pg_catalog.pg_index i JOIN teams t ON t.oid = i.indrelid
            JOIN pg_catalog.pg_namespace ns ON ns.oid = t.relnamespace)
    """).bindparams(
    bindparam("names", expanding=True, value=(*_NAMES, TEAM_OWNER_INDEX)),
    owner_index=TEAM_OWNER_INDEX,
    columns=_POSTGRES_COLUMNS,
    constraints=_POSTGRES_CONSTRAINTS,
)


async def team_authorization_available(connection: AsyncConnection) -> bool:
    transaction = connection.get_transaction()
    if transaction is None or connection.dialect.name not in (SQLITE, POSTGRESQL):
        raise ClaimSourcesRejected()
    revision = await claim_basis_revision(connection)
    if connection.dialect.name == SQLITE:
        row = (await connection.execute(_SQLITE_SHAPE)).one()
        absent = row == (0, 0, 0)
        exact = row == (len(_SQLITE_DDL), len(_SQLITE_DDL), 0)
    else:
        absent, exact = (await connection.execute(_POSTGRES_SHAPE)).one()
    current = revision in (
        TEAM_AUTHORIZATION_REVISION,
        GRAPH_DEFAULT_REVISION,
        WEBHOOK_BINDING_REVISION,
        ARTIFACT_READS_REVISION,
        RUN_LIST_REVISION,
    )
    if not current:
        await first_claim_basis_available(connection)
    if (
        not transaction.is_active
        or connection.get_transaction() is not transaction
        or (exact if current else absent) is not True
    ):
        raise ClaimSourcesRejected()
    return current
