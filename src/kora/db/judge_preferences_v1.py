from sqlalchemy import CheckConstraint, Column, ForeignKey
from sqlalchemy.schema import SchemaItem

from kora.db.graph_preparation_v1 import ascii_predicate
from kora.db.types import POSTGRESQL, SQLITE, collated_text

JUDGE_PREFERENCES_REVISION = "judge_preferences_0046"
DOCUMENT_BYTES = 4096


def judge_preference_elements() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "graph_version_id",
            collated_text(26),
            ForeignKey("graph_version.id"),
            primary_key=True,
        ),
        Column("actor_digest", collated_text(64), primary_key=True),
        Column("revision", collated_text(64), nullable=False),
        Column("document", collated_text(DOCUMENT_BYTES), nullable=False),
        *(
            CheckConstraint(
                ascii_predicate(dialect, name, "0-9a-f", "= 64"),
                name=f"{name}_domain",
            ).ddl_if(dialect=dialect)
            for name in ("actor_digest", "revision")
            for dialect in (SQLITE, POSTGRESQL)
        ),
        CheckConstraint(
            "typeof(document) = 'text' AND instr(document, char(0)) = 0 AND "
            f"length(CAST(document AS BLOB)) BETWEEN 1 AND {DOCUMENT_BYTES}",
            name="document_size",
        ).ddl_if(dialect=SQLITE),
        CheckConstraint(
            f"octet_length(document) BETWEEN 1 AND {DOCUMENT_BYTES}",
            name="document_size",
        ).ddl_if(dialect=POSTGRESQL),
    )
