from sqlalchemy import Column, ForeignKeyConstraint, Integer
from sqlalchemy.schema import SchemaItem

from kora.db.types import IDENTIFIER_LENGTH, UtcTimestamp, collated_text

GRAPH_DEFAULT_REVISION = "graph_default_0037"


def graph_default_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("graph_id", collated_text(IDENTIFIER_LENGTH), primary_key=True),
        Column("number", Integer, nullable=False),
        Column("created_at", UtcTimestamp(), nullable=False),
        Column("updated_at", UtcTimestamp(), nullable=False),
        ForeignKeyConstraint(
            ("graph_id", "number"), ("graph_version.graph_id", "graph_version.number")
        ),
    )
