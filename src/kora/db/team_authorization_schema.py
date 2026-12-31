from sqlalchemy import (
    CheckConstraint,
    Connection,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    Table,
    UniqueConstraint,
    bindparam,
    text,
)
from sqlalchemy.dialects.postgresql import dialect as postgres_dialect
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateIndex, CreateTable

from kora.db.attempt_patches_v1 import DUE_INDEX
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.evaluations_v1 import RELEASE_FILTER, RELEASE_INDEX
from kora.db.evaluations_v1 import TABLES as EVALUATION_TABLES
from kora.db.experiments_v1 import TABLES as EXPERIMENT_TABLES
from kora.db.first_claim_basis import (
    TEAM_REVISIONS,
    claim_basis_revision,
    first_claim_basis_available,
)
from kora.db.personal_publication_v1 import TABLES as PERSONAL_TABLES
from kora.db.state_rotation_v1 import TABLES as STATE_TABLES
from kora.db.tables import metadata
from kora.db.team_authorization_v1 import TABLES, TEAM_OWNER_INDEX
from kora.db.types import POSTGRESQL, SQLITE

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


def _columns(tables: tuple[Table, ...]) -> tuple[str, ...]:
    return tuple(
        f"{table.name}.{column.name}:{kind}:{int(column.nullable is True)}"
        for table in sorted(tables, key=lambda item: item.name)
        for column in table.columns
        for kind in (
            column.type.compile(dialect=postgres_dialect())
            .split(" COLLATE")[0]
            .lower()
            .replace("varchar", "character varying"),
        )
    )


_POSTGRES_PURPOSE_CHECK = (
    "CHECK (purpose::text = ANY (ARRAY['cli'::character varying, "
    "'mcp'::character varying]::text[]))"
)
_POSTGRES_RESTORED_PURPOSE_CHECK = (
    "CHECK (purpose::text = ANY (ARRAY['cli'::character varying::text, "
    "'mcp'::character varying::text]))"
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
    f"ck_team_token_purpose:{_POSTGRES_PURPOSE_CHECK}",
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
        (SELECT count(*) = :objects AND bool_and(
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
                    THEN c.conname || ':' || CASE
                        WHEN c.conname <> 'ck_team_token_purpose'
                            THEN pg_catalog.pg_get_constraintdef(c.oid, true)
                        WHEN t.relname = 'team_token'
                             AND pg_catalog.pg_get_constraintdef(c.oid, true)
                                 IN (:purpose_check, :restored_purpose_check)
                            THEN :purpose_check
                        END
                    END
            FROM pg_catalog.pg_constraint c JOIN teams t ON t.oid = c.conrelid
            WHERE c.contype <> 'n' ORDER BY c.conname COLLATE "C"
        ) = CAST(:constraints AS text[])
        AND (SELECT count(*) = :indexes AND count(*) FILTER (
            WHERE i.indexrelid = pg_catalog.to_regclass(:owner_index)
        ) = :special AND bool_and(
            i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate
            AND i.indpred IS NULL AND i.indexprs IS NULL
            AND CASE WHEN i.indexrelid = pg_catalog.to_regclass(:owner_index)
                THEN pg_catalog.pg_get_indexdef(i.indexrelid) = pg_catalog.format(
                    CAST(:index_template AS text),
                    CAST(:owner_index AS text), ns.nspname)
                ELSE i.indisunique END
        ) FROM pg_catalog.pg_index i JOIN teams t ON t.oid = i.indrelid
            JOIN pg_catalog.pg_namespace ns ON ns.oid = t.relnamespace)
    """).bindparams(
    bindparam("names", expanding=True, value=(*_NAMES, TEAM_OWNER_INDEX)),
    owner_index=TEAM_OWNER_INDEX,
    index_template="CREATE INDEX %I ON %I.team_token USING btree (owner_id)",
    objects=6,
    indexes=8,
    special=1,
    columns=_columns(_TABLES),
    constraints=_POSTGRES_CONSTRAINTS,
    purpose_check=_POSTGRES_PURPOSE_CHECK,
    restored_purpose_check=_POSTGRES_RESTORED_PURPOSE_CHECK,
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
    current = revision in TEAM_REVISIONS
    if not current:
        await first_claim_basis_available(connection)
    if (
        not transaction.is_active
        or connection.get_transaction() is not transaction
        or (exact if current else absent) is not True
    ):
        raise ClaimSourcesRejected()
    return current


_PROTECTED = tuple(
    metadata.tables[name] for name in ("graph_protection", "release_candidate")
)
_PROTECTION_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=tuple(
            (
                table.name,
                str(CreateTable(table).compile(dialect=sqlite_dialect())).strip(),
            )
            for table in _PROTECTED
        ),
    )
)
_PROTECTION_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam("names", expanding=True, value=tuple(table.name for table in _PROTECTED)),
    owner_index="",
    objects=2,
    indexes=5,
    special=0,
    columns=_columns(_PROTECTED),
    constraints=(
        "ck_graph_protection_positive_revision:CHECK (revision > 0)",
        "ck_release_candidate_ir_size:CHECK (length(ir::text) >= 1 AND "
        "length(ir::text) <= 131072)",
        "ck_release_candidate_positive_number:CHECK (number > 0)",
        "fk_graph_protection_baseline_id_graph_version:FOREIGN KEY "
        "(baseline_id) REFERENCES graph_version(id)",
        "fk_graph_protection_graph_id_graph:FOREIGN KEY (graph_id) "
        "REFERENCES graph(id)",
        "fk_graph_protection_namespace_id_namespace:FOREIGN KEY "
        "(namespace_id) REFERENCES namespace(id)",
        "fk_release_candidate_author_id_team_identity:FOREIGN KEY "
        "(author_id) REFERENCES team_identity(id)",
        "fk_release_candidate_graph_id_graph_protection:FOREIGN KEY "
        "(graph_id, revision) REFERENCES graph_protection(graph_id, revision)",
        "pk_graph_protection:PRIMARY KEY (revision)",
        "pk_release_candidate:PRIMARY KEY (id)",
        "uq_graph_protection_graph_id_revision:UNIQUE (graph_id, revision)",
        "uq_release_candidate_graph_id_content_digest:UNIQUE (graph_id, "
        "content_digest)",
        "uq_release_candidate_graph_id_number:UNIQUE (graph_id, number)",
    ),
)


def protection_available(connection: Connection) -> bool:
    if connection.dialect.name == SQLITE:
        return connection.execute(_PROTECTION_SQLITE).one() == (2, 2, 0)
    return connection.execute(_PROTECTION_POSTGRES).one()[1] is True


_EVAL_TABLES = tuple(metadata.tables[name] for name, _ in EVALUATION_TABLES)
_EVAL_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=tuple(
            (
                table.name,
                str(CreateTable(table).compile(dialect=sqlite_dialect())).strip(),
            )
            for table in _EVAL_TABLES
        ),
    )
)
_EVAL_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam(
        "names", expanding=True, value=tuple(table.name for table in _EVAL_TABLES)
    ),
    owner_index="",
    objects=5,
    indexes=10,
    special=0,
    columns=_columns(_EVAL_TABLES),
    constraints=(
        "fk_eval_action_actor_id_team_identity:FOREIGN KEY (actor_id) "
        "REFERENCES team_identity(id)",
        "fk_eval_action_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES graph(id)",
        "fk_eval_action_plan_id_eval_plan:FOREIGN KEY (plan_id) "
        "REFERENCES eval_plan(id)",
        "fk_eval_job_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES graph(id)",
        "fk_eval_job_plan_id_eval_plan:FOREIGN KEY (plan_id) REFERENCES eval_plan(id)",
        "fk_eval_observation_plan_id_eval_plan:FOREIGN KEY (plan_id) "
        "REFERENCES eval_plan(id)",
        "fk_eval_observation_run_id_run:FOREIGN KEY (run_id) REFERENCES run(id)",
        "fk_eval_plan_candidate_id_release_candidate:FOREIGN KEY (candidate_id) "
        "REFERENCES release_candidate(id)",
        "fk_eval_plan_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES graph(id)",
        "fk_eval_plan_operator_id_team_identity:FOREIGN KEY (operator_id) "
        "REFERENCES team_identity(id)",
        "fk_eval_plan_reviewer_id_team_identity:FOREIGN KEY (reviewer_id) "
        "REFERENCES team_identity(id)",
        "fk_eval_plan_revision_graph_protection:FOREIGN KEY (revision) "
        "REFERENCES graph_protection(revision)",
        "fk_eval_plan_trial_id_graph_version:FOREIGN KEY (trial_id) "
        "REFERENCES graph_version(id)",
        "fk_eval_suite_author_id_team_identity:FOREIGN KEY (author_id) "
        "REFERENCES team_identity(id)",
        "fk_eval_suite_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES graph(id)",
        "pk_eval_action:PRIMARY KEY (graph_id, key)",
        "pk_eval_job:PRIMARY KEY (graph_id)",
        "pk_eval_observation:PRIMARY KEY (plan_id, slot)",
        "pk_eval_plan:PRIMARY KEY (id)",
        "pk_eval_suite:PRIMARY KEY (graph_id, digest)",
        "uq_eval_action_graph_id_number:UNIQUE (graph_id, number)",
        "uq_eval_action_plan_id_action:UNIQUE (plan_id, action)",
        "uq_eval_observation_run_id:UNIQUE (run_id)",
        "uq_eval_plan_candidate_id_revision:UNIQUE (candidate_id, revision)",
        "uq_eval_plan_graph_id_number:UNIQUE (graph_id, number)",
    ),
)


_RELEASE_SQLITE = text("""
    SELECT NOT EXISTS (SELECT 1 FROM sqlite_temp_schema
                       WHERE name COLLATE NOCASE = :name)
        AND EXISTS (SELECT 1 FROM main.sqlite_schema WHERE name = :name
                    AND tbl_name = 'graph_version' AND type = 'index' AND sql = :ddl)
    """).bindparams(
    name=RELEASE_INDEX,
    ddl=f"CREATE INDEX {RELEASE_INDEX} ON graph_version "
    f"(graph_id, number, id) WHERE {RELEASE_FILTER}",
)
_RELEASE_POSTGRES = text("""
    SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
        JOIN pg_catalog.pg_namespace ns ON ns.oid = t.relnamespace
        JOIN pg_catalog.pg_class rev
          ON rev.oid = pg_catalog.to_regclass('alembic_version')
        WHERE i.indexrelid = pg_catalog.to_regclass(:name)
          AND t.oid = pg_catalog.to_regclass('graph_version')
          AND t.relnamespace = rev.relnamespace AND t.relowner = rev.relowner
          AND i.indisvalid AND i.indisready AND i.indislive AND i.indimmediate
          AND pg_catalog.pg_get_indexdef(i.indexrelid) = pg_catalog.format(
              'CREATE INDEX %I ON %I.graph_version USING btree '
              '(graph_id, number, id) WHERE ((status)::text <> ''trial''::text)',
              CAST(:name AS text), ns.nspname))
    """).bindparams(name=RELEASE_INDEX)


def evaluations_available(connection: Connection) -> bool:
    if connection.dialect.name == SQLITE:
        return connection.scalar(_RELEASE_SQLITE) == 1 and connection.execute(
            _EVAL_SQLITE
        ).one() == (5, 5, 0)
    return (
        connection.scalar(_RELEASE_POSTGRES) is True
        and connection.execute(_EVAL_POSTGRES).one()[1] is True
    )


_EXPERIMENT_TABLES = tuple(metadata.tables[name] for name, _ in EXPERIMENT_TABLES)
_EXPERIMENT_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=tuple(
            (
                table.name,
                str(CreateTable(table).compile(dialect=sqlite_dialect())).strip(),
            )
            for table in _EXPERIMENT_TABLES
        ),
    )
)
_EXPERIMENT_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam(
        "names", expanding=True, value=tuple(table.name for table in _EXPERIMENT_TABLES)
    ),
    owner_index="",
    objects=3,
    indexes=9,
    special=0,
    columns=_columns(_EXPERIMENT_TABLES),
    constraints=(
        "fk_experiment_action_actor_id_team_identity:FOREIGN KEY (actor_id) "
        "REFERENCES team_identity(id)",
        "fk_experiment_action_series_id_experiment:FOREIGN KEY (series_id) "
        "REFERENCES experiment(id)",
        "fk_experiment_graph_id_graph:FOREIGN KEY (graph_id) REFERENCES graph(id)",
        "fk_experiment_id_eval_plan:FOREIGN KEY (id) REFERENCES eval_plan(id)",
        "fk_experiment_ticket_actor_id_team_identity:FOREIGN KEY (actor_id) "
        "REFERENCES team_identity(id)",
        "fk_experiment_ticket_run_id_run:FOREIGN KEY (run_id) REFERENCES run(id)",
        "fk_experiment_ticket_series_id_experiment:FOREIGN KEY (series_id) "
        "REFERENCES experiment(id)",
        "pk_experiment:PRIMARY KEY (id)",
        "pk_experiment_action:PRIMARY KEY (key_digest)",
        "pk_experiment_ticket:PRIMARY KEY (id)",
        "uq_experiment_action_series_id_number:UNIQUE (series_id, number)",
        "uq_experiment_graph_id_number:UNIQUE (graph_id, number)",
        "uq_experiment_graph_id_prompt_digest:UNIQUE (graph_id, prompt_digest)",
        "uq_experiment_ticket_run_id:UNIQUE (run_id)",
        "uq_experiment_ticket_series_id_slot:UNIQUE (series_id, slot)",
        "uq_experiment_ticket_ticket_digest:UNIQUE (ticket_digest)",
    ),
)


def experiments_available(connection: Connection) -> bool:
    if connection.dialect.name == SQLITE:
        return connection.execute(_EXPERIMENT_SQLITE).one() == (3, 3, 0)
    return connection.execute(_EXPERIMENT_POSTGRES).one()[1] is True


def _trace_availability_constraints(column: str) -> tuple[str, str]:
    return (
        f"ck_attempt_trace_{column}:CHECK ({column}::text = ANY "
        "(ARRAY['present'::text, 'truncated'::text, 'masked'::text, "
        "'unavailable'::text]))",
        f"ck_attempt_trace_{column}_content:CHECK (blob_digest IS NOT NULL "
        f"OR {column}::text = 'unavailable'::text)",
    )


_TRACE = metadata.tables["attempt_trace"]
_TRACE_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=(
            (
                _TRACE.name,
                str(CreateTable(_TRACE).compile(dialect=sqlite_dialect())).strip(),
            ),
        ),
    )
)
_TRACE_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam("names", expanding=True, value=(_TRACE.name,)),
    owner_index="",
    objects=1,
    indexes=1,
    special=0,
    columns=_columns((_TRACE,)),
    constraints=(
        *_trace_availability_constraints("availability"),
        "ck_attempt_trace_blob_digest_domain:CHECK (octet_length(blob_digest::text) "
        "= 64 AND blob_digest::text !~ '[^0-9a-f]'::text)",
        "ck_attempt_trace_candidate_count:CHECK (candidate_count >= 0)",
        "ck_attempt_trace_format_version:CHECK (format_version::text "
        "= 'attempt-trace/1'::text)",
        *_trace_availability_constraints("raw_output_availability"),
        "ck_attempt_trace_retained_bytes:CHECK (retained_bytes >= 0)",
        "ck_attempt_trace_retained_limit:CHECK (retained_bytes <= 262144)",
        "ck_attempt_trace_source_bytes:CHECK (source_bytes >= 0)",
        "ck_attempt_trace_tool_call_count:CHECK (tool_call_count >= 0)",
        "ck_attempt_trace_turn_count:CHECK (turn_count >= 0)",
        *_trace_availability_constraints("turns_availability"),
        "fk_attempt_trace_attempt_id_attempt:FOREIGN KEY (attempt_id) "
        "REFERENCES attempt(id)",
        "pk_attempt_trace:PRIMARY KEY (attempt_id)",
    ),
)


def attempt_traces_available(connection: Connection, *, previous: bool = False) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else 1
        return connection.execute(_TRACE_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_TRACE_POSTGRES).one()
    return (absent if previous else exact) is True


_REVIEW = metadata.tables["run_review"]
_REVIEW_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=(
            (
                _REVIEW.name,
                str(CreateTable(_REVIEW).compile(dialect=sqlite_dialect())).strip(),
            ),
        ),
    )
)
_REVIEW_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam("names", expanding=True, value=(_REVIEW.name,)),
    owner_index="",
    objects=1,
    indexes=1,
    special=0,
    columns=_columns((_REVIEW,)),
    constraints=(
        "fk_run_review_run_id_run:FOREIGN KEY (run_id) REFERENCES run(id)",
        "pk_run_review:PRIMARY KEY (run_id, request_key)",
    ),
)


def run_reviews_available(connection: Connection, *, previous: bool = False) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else 1
        return connection.execute(_REVIEW_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_REVIEW_POSTGRES).one()
    return (absent if previous else exact) is True


_PREFERENCE = metadata.tables["judge_preference"]
_PREFERENCE_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=(
            (
                _PREFERENCE.name,
                str(CreateTable(_PREFERENCE).compile(dialect=sqlite_dialect())).strip(),
            ),
        ),
    )
)
_PREFERENCE_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam("names", expanding=True, value=(_PREFERENCE.name,)),
    owner_index="",
    objects=1,
    indexes=1,
    special=0,
    columns=_columns((_PREFERENCE,)),
    constraints=(
        "ck_judge_preference_actor_digest_domain:CHECK "
        "(octet_length(actor_digest::text) = 64 "
        "AND actor_digest::text !~ '[^0-9a-f]'::text)",
        "ck_judge_preference_document_size:CHECK (length(document) >= 1 "
        "AND length(document) <= 4096)",
        "ck_judge_preference_revision_domain:CHECK (octet_length(revision::text) "
        "= 64 AND revision::text !~ '[^0-9a-f]'::text)",
        "fk_judge_preference_graph_version_id_graph_version:FOREIGN KEY "
        "(graph_version_id) REFERENCES graph_version(id)",
        "pk_judge_preference:PRIMARY KEY (graph_version_id, actor_digest)",
    ),
)


def judge_preferences_available(
    connection: Connection, *, previous: bool = False
) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else 1
        return connection.execute(_PREFERENCE_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_PREFERENCE_POSTGRES).one()
    return (absent if previous else exact) is True


_PATCH, _PAYLOAD = (
    metadata.tables["attempt_patch"],
    metadata.tables["attempt_patch_payload"],
)
(_DUE,) = _PATCH.indexes
_PATCH_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=tuple(
            (name, str(ddl.compile(dialect=sqlite_dialect())).strip())
            for name, ddl in (
                (_PATCH.name, CreateTable(_PATCH)),
                (_PAYLOAD.name, CreateTable(_PAYLOAD)),
                (DUE_INDEX, CreateIndex(_DUE)),
            )
        ),
    )
)
_PATCH_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam("names", expanding=True, value=(_PATCH.name, _PAYLOAD.name, DUE_INDEX)),
    owner_index=DUE_INDEX,
    index_template="CREATE INDEX %I ON %I.attempt_patch USING btree "
    "(namespace_id, next_check_at, attempt_id)",
    objects=3,
    indexes=4,
    special=1,
    columns=_columns((_PATCH, _PAYLOAD)),
    constraints=(
        "ck_attempt_patch_base_rev_domain:CHECK (base_rev::text !~ '[^0-9a-f]'::text)",
        "ck_attempt_patch_base_rev_size:CHECK (octet_length(base_rev::text) "
        "= ANY (ARRAY[40, 64]))",
        "ck_attempt_patch_payload_hashes_size:CHECK (length(page_hashes) >= 32 "
        "AND length(page_hashes) <= 1376)",
        "ck_attempt_patch_payload_size:CHECK (length(payload) <= 8388608)",
        "ck_attempt_patch_scheduled:CHECK (stored OR next_check_at IS NULL)",
        "ck_attempt_patch_sha256_domain:CHECK (octet_length(sha256::text) "
        "= 64 AND sha256::text !~ '[^0-9a-f]'::text)",
        "ck_attempt_patch_size_domain:CHECK (size_bytes >= 0 AND "
        "size_bytes <= 8388608)",
        "fk_attempt_patch_attempt_id_attempt:FOREIGN KEY (attempt_id) "
        "REFERENCES attempt(id)",
        "fk_attempt_patch_namespace_id_namespace:FOREIGN KEY (namespace_id) "
        "REFERENCES namespace(id)",
        "fk_attempt_patch_payload_attempt_id_attempt_patch:FOREIGN KEY "
        "(attempt_id) REFERENCES attempt_patch(attempt_id)",
        "fk_attempt_patch_run_id_run:FOREIGN KEY (run_id) REFERENCES run(id)",
        "pk_attempt_patch:PRIMARY KEY (attempt_id)",
        "pk_attempt_patch_payload:PRIMARY KEY (attempt_id)",
        "uq_attempt_patch_run_id_attempt_id:UNIQUE (run_id, attempt_id)",
    ),
)


def attempt_patches_available(
    connection: Connection, *, previous: bool = False
) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else 3
        return connection.execute(_PATCH_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_PATCH_POSTGRES).one()
    return (absent if previous else exact) is True


_REVISION = metadata.tables["run_repository_revision"]
_REVISION_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=(
            (
                _REVISION.name,
                str(CreateTable(_REVISION).compile(dialect=sqlite_dialect())).strip(),
            ),
        ),
    )
)
_REVISION_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam("names", expanding=True, value=(_REVISION.name,)),
    owner_index="",
    objects=1,
    indexes=1,
    special=0,
    columns=_columns((_REVISION,)),
    constraints=(
        "ck_run_repository_revision_resolved_rev_domain:CHECK "
        "(resolved_rev::text !~ '[^0-9a-f]'::text)",
        "ck_run_repository_revision_resolved_rev_size:CHECK "
        "(octet_length(resolved_rev::text) = ANY (ARRAY[40, 64]))",
        "fk_run_repository_revision_run_id_run:FOREIGN KEY (run_id) REFERENCES run(id)",
        "pk_run_repository_revision:PRIMARY KEY (run_id, repo)",
    ),
)


def run_revisions_available(connection: Connection, *, previous: bool = False) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else 1
        return connection.execute(_REVISION_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_REVISION_POSTGRES).one()
    return (absent if previous else exact) is True


_PERSONAL_TABLES = tuple(metadata.tables[name] for name, _ in PERSONAL_TABLES)
_PERSONAL_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=tuple(
            (
                table.name,
                str(CreateTable(table).compile(dialect=sqlite_dialect())).strip(),
            )
            for table in _PERSONAL_TABLES
        ),
    )
)


def _personal_constraints(tables: tuple[Table, ...]) -> tuple[str, ...]:
    checks: list[str] = []
    for table in tables:
        for constraint in table.constraints:
            name = postgres_dialect().identifier_preparer.format_constraint(constraint)
            if isinstance(constraint, CheckConstraint):
                expression = str(constraint.sqltext)
                for column in table.columns:
                    expression = expression.replace(
                        f"length({column.name})", f"length({column.name}::text)"
                    )
                expression = expression.replace(
                    "CAST(value_json AS TEXT)", "value_json::text"
                )
                if " IN " in expression:
                    column, values = expression.removeprefix("CAST(").split(
                        " AS TEXT) IN "
                    )
                    items = ", ".join(
                        f"{item}::text" for item in values[1:-1].split(", ")
                    )
                    expression = f"{column}::text = ANY (ARRAY[{items}])"
                definition = f"CHECK ({expression})"
            else:
                if not isinstance(
                    constraint,
                    (ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint),
                ):
                    raise ValueError("Invalid publication constraint.")
                columns = ", ".join(constraint.columns.keys())
                if isinstance(constraint, ForeignKeyConstraint):
                    table_name = constraint.referred_table.name
                    definition = f"FOREIGN KEY ({columns}) REFERENCES {table_name}(id)"
                elif isinstance(constraint, PrimaryKeyConstraint):
                    definition = f"PRIMARY KEY ({columns})"
                else:
                    definition = f"UNIQUE ({columns})"
            checks.append(f"{name}:{definition}")
    return tuple(sorted(checks))


_PERSONAL_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam(
        "names", expanding=True, value=tuple(table.name for table in _PERSONAL_TABLES)
    ),
    owner_index="",
    objects=4,
    indexes=6,
    special=0,
    columns=_columns(_PERSONAL_TABLES),
    constraints=_personal_constraints(_PERSONAL_TABLES),
)


def personal_publication_available(
    connection: Connection, *, previous: bool = False
) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else len(_PERSONAL_TABLES)
        return connection.execute(_PERSONAL_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_PERSONAL_POSTGRES).one()
    return (absent if previous else exact) is True


_STATE_TABLES = tuple(metadata.tables[name] for name, _ in STATE_TABLES)
_STATE_SQLITE = _SQLITE_SHAPE.bindparams(
    bindparam(
        "definitions",
        expanding=True,
        value=tuple(
            (
                table.name,
                str(CreateTable(table).compile(dialect=sqlite_dialect())).strip(),
            )
            for table in _STATE_TABLES
        ),
    )
)


_STATE_POSTGRES = _POSTGRES_SHAPE.bindparams(
    bindparam(
        "names", expanding=True, value=tuple(table.name for table in _STATE_TABLES)
    ),
    owner_index="",
    objects=3,
    indexes=3,
    special=0,
    columns=_columns(_STATE_TABLES),
    constraints=_personal_constraints(_STATE_TABLES),
)


def state_rotation_available(connection: Connection, *, previous: bool = False) -> bool:
    if connection.dialect.name == SQLITE:
        count = 0 if previous else len(_STATE_TABLES)
        return connection.execute(_STATE_SQLITE).one() == (count, count, 0)
    absent, exact = connection.execute(_STATE_POSTGRES).one()
    return (absent if previous else exact) is True
