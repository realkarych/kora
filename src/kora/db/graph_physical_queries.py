from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple, TypeAlias

from sqlalchemy import (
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
from sqlalchemy.sql import ColumnElement, Executable
from sqlalchemy.sql.elements import TextClause

from kora.db.run_input_locator_v1 import canonical_locator_key
from kora.db.tables import NON_TERMINAL_ATTEMPT_STATUSES
from kora.db.types import PATH_LENGTH, SQLITE, canonical_json

Field: TypeAlias = ColumnElement[int] | ColumnElement[str] | ColumnElement[bytes]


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


def _owner_query(sqlite: bool) -> Executable:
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
    ) -> ColumnElement[int]:
        return (
            select(literal_column(conditions, Integer()))
            .select_from(source)
            .where(key)
            .scalar_subquery()
        )

    return select(
        matches(text("graph AS g"), text("g.id = s.graph_key"), graph_ns),
        matches(text("run AS r"), text("r.id = s.run_key"), run_scope),
        matches(
            text("graph_version AS v"), text("v.id = s.version_key"), version_scope
        ),
    ).select_from(selection)


_OWNERS = {sqlite: _owner_query(sqlite) for sqlite in (False, True)}


async def owned_runs(
    connection: AsyncConnection, namespace_id: str, runs: Sequence[RunningRun]
) -> bool:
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
    with await connection.execute(_OWNERS[sqlite], parameters) as result:
        return all(graph and run and version for graph, run, version in result)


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


def _attempt_fields(sqlite: bool) -> Sequence[Field]:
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
    return (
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
        literal_column(recovery, Integer()).label("recovery"),
    )


SQLITE_ID = canonical_locator_key("id")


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


@dataclass(frozen=True, slots=True)
class Source:
    sqlite_table: TextClause
    postgres_table: TextClause
    parent: str
    key: str
    sqlite_fields: Sequence[Field]
    postgres_fields: Sequence[Field]


NODES = Source(
    text("main.node_instance INDEXED BY sqlite_autoindex_node_instance_2"),
    text("node_instance"),
    "run_id",
    "node_path",
    _node_fields(True),
    _node_fields(False),
)
ATTEMPTS = Source(
    text("main.attempt INDEXED BY sqlite_autoindex_attempt_2"),
    text("attempt"),
    "node_instance_id",
    "number",
    _attempt_fields(True),
    _attempt_fields(False),
)


def _sqlite_batch(source: Source, seeks: Sequence[Seek]) -> Executable:
    parent = column(source.parent, String())
    key = (
        column(source.key, Integer())
        if source is ATTEMPTS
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
        if seek.after is not None:
            statement = statement.where(key > seek.after)
        branches.append(select(statement.subquery()))
    return union_all(*branches).order_by(literal_column("1"), literal_column("2"))


def _postgres_batch(source: Source, continued: bool) -> Executable:
    key = (
        column(source.key, Integer())
        if source is ATTEMPTS
        else column(source.key, String())
    )
    boundary = (
        column("boundary", Integer())
        if source is ATTEMPTS
        else column("boundary", String())
    )
    boundaries = (
        bindparam("boundaries", type_=ARRAY(Integer()))
        if source is ATTEMPTS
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
    if continued:
        statement = statement.where(key > selection.c.boundary)
    page = statement.lateral("page")
    return (
        select(selection.c.owner, page)
        .select_from(selection.join(page, true()))
        .order_by(literal_column("1"), literal_column("2"))
    )


async def read_batch(
    connection: AsyncConnection, source: Source, seeks: Sequence[Seek]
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
    with await connection.execute(statement, parameters) as result:
        return [tuple(row) for row in result]
