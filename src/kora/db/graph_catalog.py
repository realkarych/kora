from dataclasses import dataclass

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import String, case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from kora.db.graph_defaults import default_number
from kora.db.graph_deployment_reads import StoredGraphVersion
from kora.db.identifiers import is_identifier
from kora.db.tables import graph, graph_version, graph_version_read_admission
from kora.db.types import IDENTIFIER_LENGTH, SQLITE
from kora.ir.scalars import NodeId

GRAPH_NAME: TypeAdapter[str] = TypeAdapter(NodeId)


class InvalidGraphEntry(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class GraphEntry:
    name: str
    graph_id: str
    version: StoredGraphVersion | None
    retired: bool = False


def _bounded_text(value: ColumnElement[str], maximum: int) -> ColumnElement[bool]:
    return (func.typeof(value) == "text") & (func.octet_length(value) <= 2 * maximum)


async def read_graph_entries(
    connection: AsyncConnection,
    namespace_id: str,
    *,
    after: str | None = None,
    name: str | None = None,
    version_id: str | None = None,
    limit: int,
    include_retired: bool = False,
) -> tuple[GraphEntry, ...]:
    if not 1 <= limit <= 101:
        raise ValueError("invalid graph batch size")
    version = graph_version.c
    valid_version: ColumnElement[bool] = version.number > 0
    graph_id, graph_name = graph.c.id, graph.c.name
    if connection.dialect.name == SQLITE:
        valid_version = (
            valid_version
            & (func.typeof(version.number) == "integer")
            & _bounded_text(version.id, IDENTIFIER_LENGTH)
        )
        graph_id = case((_bounded_text(graph.c.id, IDENTIFIER_LENGTH), graph.c.id))
        graph_name = case((_bounded_text(graph.c.name, 64), graph.c.name))
    selection = (
        select(version.id)
        .where(
            version.graph_id == graph.c.id,
            version.number == default_number(graph.c.id)
            if version_id is None
            else version.id == version_id,
            version.status.in_(("active", "retired"))
            if include_retired and version_id is not None
            else version.status == literal_column("'active'", String()),
        )
        .limit(1)
        .correlate(graph)
        .scalar_subquery()
    )
    admission = graph_version_read_admission.c
    statement = (
        select(
            graph_name,
            graph_id,
            case((version.id.is_(None), None), (valid_version, version.id), else_=""),
            case((valid_version, version.number)),
            (admission.format_version == 1) & (version.value_encoding_version == 1),
            version.status == "retired",
        )
        .select_from(graph)
        .outerjoin(
            graph_version, (version.graph_id == graph.c.id) & (version.id == selection)
        )
        .outerjoin(
            graph_version_read_admission, admission.graph_version_id == version.id
        )
        .where(graph.c.namespace_id == namespace_id)
        .order_by(graph.c.name)
        .limit(limit)
    )
    if after is not None:
        statement = statement.where(graph.c.name > after)
    if name is not None:
        statement = statement.where(graph.c.name == name)
    entries: list[GraphEntry] = []
    try:
        with await connection.execute(statement) as result:
            for raw_name, identity, selected, number, admitted, retired in result:
                if not isinstance(identity, str) or not is_identifier(identity):
                    raise InvalidGraphEntry()
                release = None
                if selected is not None:
                    if (
                        not isinstance(selected, str)
                        or not is_identifier(selected)
                        or type(number) is not int
                        or not 1 <= number <= 9007199254740991
                    ):
                        raise InvalidGraphEntry()
                    if admitted:
                        release = StoredGraphVersion(selected, number)
                entries.append(
                    GraphEntry(
                        GRAPH_NAME.validate_python(raw_name),
                        identity,
                        release,
                        bool(retired),
                    )
                )
    except (UnicodeError, ValidationError):
        raise InvalidGraphEntry() from None
    return tuple(entries)
