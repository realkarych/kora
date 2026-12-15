from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import NamedTuple, TypeAlias

from sqlalchemy import (
    Boolean,
    Integer,
    LargeBinary,
    Select,
    String,
    bindparam,
    case,
    column,
    func,
    literal_column,
    select,
    text,
    true,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement, CompoundSelect, Executable
from sqlalchemy.sql.elements import TextClause

from kora.db.admission_reason_query import BOUNDED, EXPANDED, REASONS
from kora.db.admission_wait_v1 import OPEN_ROWS
from kora.db.graph_publication_ordinal_v1 import POSITIVE_INTEGER
from kora.db.run_input_locator_v1 import canonical_locator_key
from kora.db.tables import FINISHED_NODE_STATUSES, NON_TERMINAL_ATTEMPT_STATUSES
from kora.db.types import PATH_LENGTH, SQLITE, canonical_json

Field: TypeAlias = (
    ColumnElement[int]
    | ColumnElement[str]
    | ColumnElement[bytes]
    | ColumnElement[datetime]
    | ColumnElement[bool]
)


class RunningRun(NamedTuple):
    graph_id: str
    run_id: str
    version_id: str


@dataclass(frozen=True, slots=True)
class Seek:
    owner: str
    after: str | int | None
    limit: int


def _equal(field: str, expected: str, width: int) -> str:
    return (
        f"CASE WHEN typeof({field}) = 'text' AND octet_length({field}) <= {2 * width} "
        f"THEN {field} = {expected} END"
    )


def _owner_query(sqlite: bool, pinned: bool) -> Executable:
    if sqlite:
        scope = text("""
            SELECT json_extract(value, '$[0]') AS graph_key,
                   json_extract(value, '$[1]') AS run_key,
                   json_extract(value, '$[2]') AS version_key, :ns AS ns
            FROM json_each(:keys)
        """)
        graph_ns = _equal("g.namespace_id", "s.ns", 26)
        run_scope = " AND ".join(
            (
                _equal("r.namespace_id", "s.ns", 26),
                _equal("r.graph_id", "s.graph_key", 26),
                _equal("r.graph_version_id", "s.version_key", 26),
                _equal("r.status", "'running'", 7),
            )
        )
        version_scope = _equal("v.graph_id", "s.graph_key", 26)
    else:
        scope = text("""
            SELECT graph_key, run_key, version_key, CAST(:ns AS varchar) AS ns
            FROM unnest(CAST(:graphs AS varchar[]), CAST(:runs AS varchar[]),
                        CAST(:versions AS varchar[]))
                AS selection(graph_key, run_key, version_key)
        """)
        graph_ns = "g.namespace_id = s.ns"
        run_scope = """
            r.namespace_id = s.ns AND r.graph_id = s.graph_key
            AND r.graph_version_id = s.version_key AND r.status = 'running'
        """
        version_scope = "v.graph_id = s.graph_key"
    selection = (
        scope.columns(
            column("graph_key", String()),
            column("run_key", String()),
            column("version_key", String()),
            column("ns", String()),
        )
        .cte("s")
        .prefix_with("MATERIALIZED")
    )

    def matches(
        source: TextClause, key: TextClause, conditions: str
    ) -> ColumnElement[bool]:
        return (
            select(literal_column(conditions, Boolean()))
            .select_from(source)
            .where(key)
            .scalar_subquery()
        )

    graph = matches(text("graph AS g"), text("g.id = s.graph_key"), graph_ns)
    run = matches(text("run AS r"), text("r.id = s.run_key"), run_scope)
    if pinned:
        valid = POSITIVE_INTEGER if sqlite else "v.number > 0"
        ordinal = (
            select(
                literal_column(
                    f"CASE WHEN ({version_scope}) AND {valid} THEN v.number END",
                    Integer(),
                )
            )
            .select_from(text("graph_version AS v"))
            .where(text("v.id = s.version_key"))
            .scalar_subquery()
        )
        return select(selection.c.run_key, case((graph & run, ordinal))).select_from(
            selection
        )
    return select(
        graph,
        run,
        matches(
            text("graph_version AS v"), text("v.id = s.version_key"), version_scope
        ),
    ).select_from(selection)


_OWNERS = {
    (sqlite, pinned): _owner_query(sqlite, pinned)
    for sqlite in (False, True)
    for pinned in (False, True)
}


async def owner_facts(
    connection: AsyncConnection,
    namespace_id: str,
    runs: Sequence[RunningRun],
    *,
    pinned: bool,
) -> dict[str, int] | None:
    sqlite = connection.dialect.name == SQLITE
    parameters: dict[str, object] = {"ns": namespace_id}
    if sqlite:
        parameters["keys"] = canonical_json([list(run) for run in runs])
    else:
        parameters.update(
            graphs=[run.graph_id for run in runs],
            runs=[run.run_id for run in runs],
            versions=[run.version_id for run in runs],
        )
    with await connection.execute(_OWNERS[sqlite, pinned], parameters) as result:
        if not pinned:
            return (
                {}
                if all(graph and run and version for graph, run, version in result)
                else None
            )
        numbers: dict[str, int] = {}
        for key, number in result:
            if number is None:
                return None
            numbers[key] = number
        return numbers


def _codes(
    field: str, active: tuple[str, ...], inactive: tuple[str, ...], sqlite: bool
) -> ColumnElement[int]:
    value = (
        f"CASE WHEN {field} IN {active} THEN 1 WHEN {field} IN {inactive} THEN 0 END"
    )
    if sqlite:
        width = 2 * max(map(len, active + inactive))
        value = (
            f"CASE WHEN typeof({field}) = 'text' AND octet_length({field}) <= {width} "
            f"THEN {value} END"
        )
    return literal_column(value, Integer()).label(field)


SQLITE_ID = canonical_locator_key("id")


def _attempt_fields(
    sqlite: bool, *, include_recovery_id: bool = False
) -> Sequence[Field]:
    number = "number"
    recovery = "recovery_required::integer"
    if sqlite:
        number = """
            CASE WHEN typeof(number) = 'integer'
            AND number BETWEEN 1 AND 2147483647 THEN number END
        """
        recovery = """
            CASE WHEN typeof(recovery_required) = 'integer'
            AND recovery_required IN (0,1) THEN recovery_required END
        """
    flag = literal_column(recovery, Integer()).label("recovery")
    fields = (
        literal_column(number, Integer()).label("ordinal"),
        _codes(
            "status",
            NON_TERMINAL_ATTEMPT_STATUSES,
            ("succeeded", "failed", "cancelled", "lost"),
            sqlite,
        ),
        _codes(
            "execution_state", ("unknown", "live"), ("stopped", "not_started"), sqlite
        ),
        flag,
    )
    if not include_recovery_id:
        return fields
    identity: ColumnElement[str] = column("id", String())
    if sqlite:
        identity = case((literal_column(SQLITE_ID), identity))
    return (*fields, case((flag == 1, identity)).label("recovery_id"))


def _node_fields(sqlite: bool) -> Sequence[Field]:
    if not sqlite:
        return (column("node_path", String()), column("id", String()))
    path = column("node_path", String())
    valid = (func.typeof(path) == "text") & func.octet_length(path).between(
        1, 4 * PATH_LENGTH
    )
    return (
        case((valid, path.cast(LargeBinary()))).label("path_bytes"),
        case((literal_column(SQLITE_ID), column("id", String()))).label("node_id"),
    )


NODE_STATUSES = (
    "pending",
    "ready",
    "queued",
    "running",
    "waiting",
    *FINISHED_NODE_STATUSES,
)


def _observed_fields(sqlite: bool) -> Sequence[Field]:
    top = "top_level::integer"
    state = f"CASE WHEN status IN {NODE_STATUSES} THEN status END"
    if sqlite:
        top = """
            CASE WHEN typeof(top_level) = 'integer'
            AND top_level IN (0,1) THEN top_level END
        """
        width = 2 * max(map(len, NODE_STATUSES))
        state = (
            f"CASE WHEN typeof(status) = 'text' AND octet_length(status) <= {width} "
            f"THEN {state} END"
        )
    return (
        *_node_fields(sqlite),
        literal_column(top, Integer()).label("is_top"),
        literal_column(state, String()).label("node_state"),
    )


OTHER_WAIT_KINDS = ("timer", "approval", "event", "poll", "retry_backoff")
WAIT_KINDS = (*OTHER_WAIT_KINDS, "admission")


def _wait_fields(sqlite: bool) -> Sequence[Field]:
    identity = column("id", String())
    admission = (
        "CASE WHEN kind = 'admission' AND attempt_id IS NULL THEN 1 "
        f"WHEN kind IN {OTHER_WAIT_KINDS} THEN 0 END"
    )
    if sqlite:
        identity = case((literal_column(SQLITE_ID), identity)).label("wait_id")
        width = 2 * max(map(len, WAIT_KINDS))
        admission = (
            f"CASE WHEN typeof(kind) = 'text' AND octet_length(kind) <= {width} "
            f"THEN {admission} END"
        )
    return (identity, literal_column(admission, Integer()).label("admission"))


@dataclass(frozen=True, slots=True)
class Source:
    sqlite_table: TextClause
    postgres_table: TextClause
    parent: str
    key: str
    sqlite_fields: Sequence[Field]
    postgres_fields: Sequence[Field]
    open_waits: bool = False
    admission_reasons: bool = False

    @property
    def numeric_key(self) -> bool:
        return self.key == "number"


NODES = Source(
    text("main.node_instance INDEXED BY sqlite_autoindex_node_instance_2"),
    text("node_instance"),
    "run_id",
    "node_path",
    _node_fields(True),
    _node_fields(False),
)
OBSERVED_NODES = Source(
    NODES.sqlite_table,
    NODES.postgres_table,
    "run_id",
    "node_path",
    _observed_fields(True),
    _observed_fields(False),
)
OPEN_WAITS = Source(
    text("main.wait INDEXED BY ix_wait_open_owner"),
    text("wait"),
    "node_instance_id",
    "id",
    _wait_fields(True),
    _wait_fields(False),
    open_waits=True,
)
ATTEMPTS = Source(
    text("main.attempt INDEXED BY sqlite_autoindex_attempt_2"),
    text("attempt"),
    "node_instance_id",
    "number",
    _attempt_fields(True),
    _attempt_fields(False),
)
RECOVERY_ATTEMPTS = replace(
    ATTEMPTS,
    sqlite_fields=_attempt_fields(True, include_recovery_id=True),
    postgres_fields=_attempt_fields(False, include_recovery_id=True),
)
RESERVATIONS = replace(
    ATTEMPTS,
    sqlite_fields=ATTEMPTS.sqlite_fields[:2],
    postgres_fields=ATTEMPTS.postgres_fields[:2],
)


def _sqlite_batch(source: Source, seeks: Sequence[Seek]) -> CompoundSelect[object]:
    parent = column(source.parent, String())
    key = (
        column(source.key, Integer())
        if source.numeric_key
        else column(source.key, String())
    )
    branches: list[Select[object]] = []
    for seek in seeks:
        statement = (
            select(parent, *source.sqlite_fields)
            .select_from(source.sqlite_table)
            .where(parent == seek.owner)
            .order_by(key)
            .limit(seek.limit)
        )
        if source.open_waits:
            statement = statement.where(literal_column(OPEN_ROWS))
        if seek.after is not None:
            statement = statement.where(key > seek.after)
        branches.append(select(statement.subquery()))
    return union_all(*branches)


def _postgres_batch(source: Source, continued: bool) -> Select[object]:
    key = (
        column(source.key, Integer())
        if source.numeric_key
        else column(source.key, String())
    )
    boundary = (
        column("boundary", Integer())
        if source.numeric_key
        else column("boundary", String())
    )
    boundaries = (
        bindparam("boundaries", type_=ARRAY(Integer()))
        if source.numeric_key
        else bindparam("boundaries", type_=ARRAY(String()))
    )
    selection = (
        func.unnest(
            bindparam("owners", type_=ARRAY(String())),
            boundaries,
            bindparam("limits", type_=ARRAY(Integer())),
        )
        .table_valued(
            column("owner", String()),
            boundary,
            column("quota", Integer()),
        )
        .render_derived("selection")
    )
    statement = (
        select(*source.postgres_fields)
        .select_from(source.postgres_table)
        .where(column(source.parent, String()) == selection.c.owner)
        .correlate(selection)
        .order_by(key)
        .limit(selection.c.quota)
    )
    if source.open_waits:
        statement = statement.where(literal_column(OPEN_ROWS))
    if continued:
        statement = statement.where(key > selection.c.boundary)
    page = statement.lateral("page")
    return select(selection.c.owner, page).select_from(selection.join(page, true()))


async def read_batch(
    connection: AsyncConnection, source: Source, seeks: Sequence[Seek], capacity: int
) -> list[tuple[object, ...]]:
    parameters: dict[str, object] = {}
    if connection.dialect.name == SQLITE:
        statement = _sqlite_batch(source, seeks)
    else:
        statement = _postgres_batch(source, seeks[0].after is not None)
        parameters.update(
            owners=[seek.owner for seek in seeks],
            boundaries=[seek.after for seek in seeks],
            limits=[seek.limit for seek in seeks],
        )
    query: Executable
    if source.admission_reasons and connection.dialect.name != SQLITE:
        limited = (
            statement.limit(capacity)
            .cte("reason_candidates")
            .prefix_with("MATERIALIZED")
        )
        query = REASONS.add_cte(limited, EXPANDED, BOUNDED)
    elif sum(seek.limit for seek in seeks) > capacity:
        query = statement.limit(capacity)
    else:
        query = statement.order_by(literal_column("1"), literal_column("2"))
    with await connection.execute(query, parameters) as result:
        return [tuple(row) for row in result]
