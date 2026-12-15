from dataclasses import dataclass, replace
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

from kora.db.graph_physical_queries import OPEN_WAITS, Field
from kora.db.graph_physical_work import PhysicalWorkRejected
from kora.db.graph_publication_ordinal_v1 import POSITIVE_INTEGER
from kora.db.tables import OUTSTANDING_RUN_STATUSES
from kora.db.types import IDENTIFIER_LENGTH, SQLITE, TIMESTAMP_TEXT_LENGTH

RUN_STATUSES = (*OUTSTANDING_RUN_STATUSES, "succeeded", "failed", "cancelled")


def run_text(value: object, encoding: str) -> str:
    if isinstance(value, bytes):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            value = None
    if isinstance(value, str):
        return value
    raise PhysicalWorkRejected()


def run_time(value: object, encoding: str) -> datetime:
    if isinstance(value, datetime):
        return value
    raw = run_text(value, encoding)
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        moment = None
    if (
        moment is None
        or not raw.endswith("+00:00")
        or moment.isoformat(timespec="microseconds") != raw
    ):
        raise PhysicalWorkRejected()
    return moment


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


@dataclass(frozen=True, slots=True)
class RunColumns:
    sqlite: bool

    def scalar(
        self, field: str, width: int
    ) -> ColumnElement[str] | ColumnElement[bytes]:
        if self.sqlite:
            return literal_column(_sqlite_text(field, width), LargeBinary())
        return literal_column(field, String())

    def key(self, field: str) -> ColumnElement[str]:
        value = (
            _sqlite_text(field, IDENTIFIER_LENGTH, binary=False)
            if self.sqlite
            else field
        )
        return literal_column(value, String())

    def timestamp(self, field: str) -> ColumnElement[bytes] | ColumnElement[datetime]:
        if self.sqlite:
            return literal_column(
                _sqlite_text(field, TIMESTAMP_TEXT_LENGTH), LargeBinary()
            )
        return literal_column(_postgres_time(field), DateTime(timezone=True))

    def version_number(self) -> ColumnElement[int]:
        graph_id = self.key("r.graph_id")
        positive = literal_column(
            POSITIVE_INTEGER if self.sqlite else "v.number > 0", Boolean()
        )
        return (
            select(
                case(
                    (
                        (self.key("v.graph_id") == graph_id) & positive,
                        literal_column("v.number", Integer()),
                    )
                )
            )
            .select_from(text("graph_version AS v"))
            .where(literal_column("v.id", String()) == self.key("r.graph_version_id"))
            .scalar_subquery()
        )


def _current_wait_fields(sqlite: bool) -> tuple[Field, ...]:
    identity, admission = (
        OPEN_WAITS.sqlite_fields if sqlite else OPEN_WAITS.postgres_fields
    )
    kind = case((admission.is_not(None), literal_column("kind", String())))
    wake = RunColumns(sqlite).timestamp("wake_at")
    return (
        identity,
        kind.label("wait_kind"),
        case((admission == literal_column("1", Integer()), wake)).label(
            "admission_wake"
        ),
        literal_column("wake_at IS NULL", Boolean()).label("unscheduled"),
    )


CURRENT_WAITS = replace(
    OPEN_WAITS,
    sqlite_fields=_current_wait_fields(True),
    postgres_fields=_current_wait_fields(False),
)

EXPLAINED_WAITS = replace(
    CURRENT_WAITS,
    admission_reasons=True,
    sqlite_fields=(
        *CURRENT_WAITS.sqlite_fields,
        literal_column(
            "CASE WHEN typeof(kind) = 'text' AND octet_length(kind) <= 18 THEN "
            "CASE WHEN kind = 'admission' AND attempt_id IS NULL "
            "AND typeof(reason) = 'text' AND octet_length(reason) <= 8192 "
            "THEN CAST(reason AS BLOB) END END",
            LargeBinary(),
        ).label("stored"),
    ),
    postgres_fields=(
        *CURRENT_WAITS.postgres_fields,
        literal_column(
            "CASE WHEN kind = 'admission' AND attempt_id IS NULL THEN reason END",
            LargeBinary(),
        ).label("stored"),
    ),
)


def _owner_query(sqlite: bool) -> Executable:
    fields = RunColumns(sqlite)
    namespace = bindparam("ns", type_=String())
    graph_id = fields.key("r.graph_id")
    graph_name = (
        select(
            case(
                (fields.key("g.namespace_id") == namespace, fields.scalar("g.name", 64))
            )
        )
        .select_from(text("graph AS g"))
        .where(literal_column("g.id", String()) == graph_id)
        .scalar_subquery()
    )
    return (
        select(
            fields.scalar("r.graph_id", IDENTIFIER_LENGTH),
            fields.scalar("r.graph_version_id", IDENTIFIER_LENGTH),
            fields.scalar("r.status", 9),
            fields.timestamp("r.created_at"),
            fields.timestamp("r.started_at"),
            literal_column("r.started_at IS NULL", Boolean()),
            fields.timestamp("r.finished_at"),
            literal_column("r.finished_at IS NULL", Boolean()),
            graph_name,
            fields.version_number(),
            fields.timestamp("r.target_held_since"),
            literal_column("r.target_held_since IS NULL", Boolean()),
        )
        .select_from(text("run AS r"))
        .where(
            literal_column("r.id", String()) == bindparam("run_id"),
            fields.key("r.namespace_id") == namespace,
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
