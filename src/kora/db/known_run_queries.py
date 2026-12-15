from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    LargeBinary,
    String,
    bindparam,
    case,
    literal_column,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement, Executable

from kora.db.graph_publication_ordinal_v1 import POSITIVE_INTEGER
from kora.db.types import IDENTIFIER_LENGTH, SQLITE, TIMESTAMP_TEXT_LENGTH


def _sqlite_text(field: str, width: int, *, binary: bool = True) -> str:
    value = f"CAST({field} AS BLOB)" if binary else field
    return (
        f"CASE WHEN typeof({field}) = 'text' AND octet_length({field}) <= {2 * width} "
        f"THEN {value} END"
    )


def _postgres_time(field: str) -> str:
    return (
        f"CASE WHEN {field} >= '0001-01-01 00:00:00+00' "
        f"AND {field} < '10000-01-01 00:00:00+00' THEN {field} END"
    )


def _owner_query(sqlite: bool) -> Executable:
    def scalar(field: str, width: int) -> ColumnElement[str] | ColumnElement[bytes]:
        if sqlite:
            return literal_column(_sqlite_text(field, width), LargeBinary())
        return literal_column(field, String())

    def key(field: str) -> ColumnElement[str]:
        value = (
            _sqlite_text(field, IDENTIFIER_LENGTH, binary=False) if sqlite else field
        )
        return literal_column(value, String())

    def timestamp(field: str) -> ColumnElement[bytes] | ColumnElement[datetime]:
        if sqlite:
            return literal_column(
                _sqlite_text(field, TIMESTAMP_TEXT_LENGTH), LargeBinary()
            )
        return literal_column(_postgres_time(field), DateTime(timezone=True))

    namespace = bindparam("ns", type_=String())
    graph_id = key("r.graph_id")
    graph_name = (
        select(case((key("g.namespace_id") == namespace, scalar("g.name", 64))))
        .select_from(text("graph AS g"))
        .where(literal_column("g.id", String()) == graph_id)
        .scalar_subquery()
    )
    positive = literal_column(POSITIVE_INTEGER if sqlite else "v.number > 0", Boolean())
    version_number = (
        select(
            case(
                (
                    (key("v.graph_id") == graph_id) & positive,
                    literal_column("v.number", Integer()),
                )
            )
        )
        .select_from(text("graph_version AS v"))
        .where(literal_column("v.id", String()) == key("r.graph_version_id"))
        .scalar_subquery()
    )
    return (
        select(
            scalar("r.graph_id", IDENTIFIER_LENGTH),
            scalar("r.graph_version_id", IDENTIFIER_LENGTH),
            scalar("r.status", 9),
            timestamp("r.created_at"),
            timestamp("r.started_at"),
            literal_column("r.started_at IS NULL", Boolean()),
            timestamp("r.finished_at"),
            literal_column("r.finished_at IS NULL", Boolean()),
            graph_name,
            version_number,
            timestamp("r.target_held_since"),
            literal_column("r.target_held_since IS NULL", Boolean()),
        )
        .select_from(text("run AS r"))
        .where(
            literal_column("r.id", String()) == bindparam("run_id"),
            key("r.namespace_id") == namespace,
        )
    )


_OWNER = {sqlite: _owner_query(sqlite) for sqlite in (False, True)}


async def known_run_row(
    connection: AsyncConnection, namespace_id: str, run_id: str
) -> tuple[object, ...] | None:
    statement = _OWNER[connection.dialect.name == SQLITE]
    with await connection.execute(
        statement, {"ns": namespace_id, "run_id": run_id}
    ) as result:
        row = result.one_or_none()
        return None if row is None else tuple(row)
