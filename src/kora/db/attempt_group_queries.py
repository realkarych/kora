from collections.abc import Mapping, Sequence

from sqlalchemy import (
    Boolean,
    Integer,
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
    tuple_,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import Executable

from kora.db.graph_preparation_v1 import ULID_ALPHABET, ascii_predicate
from kora.db.identifiers import IDENTIFIER_LENGTH
from kora.db.run_input_locator_v1 import canonical_locator_key
from kora.db.types import POSTGRESQL, SQLITE

_OWNER = column("node_instance_id", String())
_KEY = column("id", String())
_FLAG = column("recovery_required", Integer())
_SQLITE_INDEX = text("main.attempt INDEXED BY ix_attempt_run_recovery")
_SQLITE_FLAG = literal_column(
    "CASE WHEN typeof(recovery_required) = 'integer' "
    "AND recovery_required IN (0, 1) THEN recovery_required END",
    Integer(),
)
_SQLITE_ID = case((literal_column(canonical_locator_key("id")), _KEY))
_POSTGRES_ID = case(
    (
        literal_column(
            ascii_predicate(
                POSTGRESQL, "id", ULID_ALPHABET, f"= {IDENTIFIER_LENGTH}", "0-7"
            )
        ),
        _KEY,
    )
)


async def probe_flags(
    connection: AsyncConnection, owners: Sequence[str], above: int | None
) -> list[object]:
    branches: list[Select[tuple[int]]] = []
    parameters: dict[str, object] = {}
    for index, owner in enumerate(owners):
        label = f"node_{index}"
        parameters[label] = owner
        seek = (
            select(_SQLITE_FLAG.label("checked_flag"))
            .select_from(_SQLITE_INDEX)
            .where(_OWNER == bindparam(label, type_=String()))
            .order_by(_FLAG)
            .limit(1)
        )
        if above is not None:
            seek = seek.where(_FLAG > above)
        branches.append(select(seek.subquery().c.checked_flag))
    with await connection.execute(union_all(*branches), parameters) as result:
        return list(result.scalars())


def _sqlite_ranges(
    starts: Mapping[str, str | None],
    ceiling: str | None,
    parameters: dict[str, object],
) -> Executable:
    branches: list[Select[object]] = []
    for index, (owner, start) in enumerate(starts.items()):
        node = f"node_{index}"
        parameters[node] = owner
        seek = (
            select(
                _OWNER,
                _SQLITE_FLAG.label("checked_flag"),
                _SQLITE_ID.label("attempt_key"),
            )
            .select_from(_SQLITE_INDEX)
            .where(
                _OWNER == bindparam(node, type_=String()),
                _FLAG == bindparam("flag", type_=Integer()),
            )
            .order_by(_KEY)
            .limit(bindparam("quota", type_=Integer()))
        )
        if start is not None:
            after = f"after_{index}"
            parameters[after] = start
            seek = seek.where(_KEY > bindparam(after, type_=String()))
        if ceiling is not None:
            seek = seek.where(_KEY <= bindparam("ceiling", type_=String()))
        branches.append(select(seek.subquery()))
    return union_all(*branches)


def _postgres_ranges(continued: bool, bounded: bool) -> Executable:
    selection = (
        func.unnest(
            bindparam("owners", type_=ARRAY(String())),
            bindparam("starts", type_=ARRAY(String())),
        )
        .table_valued(column("owner", String()), column("boundary", String()))
        .render_derived("selection")
    )
    flag = column("recovery_required", Boolean())
    value = bindparam("flag", type_=Boolean())
    lower = (
        tuple_(flag, _KEY) > tuple_(value, selection.c.boundary)
        if continued
        else flag >= value
    )
    upper = (
        tuple_(flag, _KEY) <= tuple_(value, bindparam("ceiling", type_=String()))
        if bounded
        else flag <= value
    )
    page = (
        select(_OWNER, flag, _POSTGRES_ID.label("attempt_key"))
        .select_from(text("ONLY attempt"))
        .where(_OWNER == selection.c.owner, lower, upper)
        .correlate(selection)
        .order_by(flag, _KEY)
        .limit(bindparam("quota", type_=Integer()))
        .lateral("attempt_range")
    )
    return select(page).select_from(selection.join(page, true()))


async def read_ranges(
    connection: AsyncConnection,
    starts: Mapping[str, str | None],
    recovery: bool,
    ceiling: str | None,
    quota: int,
) -> list[tuple[object, ...]]:
    parameters: dict[str, object] = {"quota": quota}
    if ceiling is not None:
        parameters["ceiling"] = ceiling
    if connection.dialect.name == SQLITE:
        parameters["flag"] = int(recovery)
        statement = _sqlite_ranges(starts, ceiling, parameters)
    else:
        parameters.update(
            flag=recovery, owners=list(starts), starts=list(starts.values())
        )
        statement = _postgres_ranges(
            next(iter(starts.values())) is not None, ceiling is not None
        )
    with await connection.execute(statement, parameters) as result:
        return [tuple(row) for row in result]
