from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    UniqueConstraint,
)
from sqlalchemy.schema import SchemaItem

from kora.db.types import UtcTimestamp, collated_text

PROTECTION_REVISION = "graph_protection_0041"
CANDIDATE_BYTES = 131072


def _reference(name: str, target: str) -> Column[str]:
    return Column(name, collated_text(26), ForeignKey(target), nullable=False)


def _digest(name: str) -> Column[str]:
    return Column(name, collated_text(64), nullable=False)


def protection_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("revision", Integer, primary_key=True, autoincrement=False),
        CheckConstraint("revision > 0", name="positive_revision"),
        _reference("namespace_id", "namespace.id"),
        _reference("graph_id", "graph.id"),
        _reference("baseline_id", "graph_version.id"),
        _digest("baseline_digest"),
        _digest("shape_digest"),
        _digest("prompt_digest"),
        _digest("suite_digest"),
        _digest("rules_digest"),
        _digest("settings_digest"),
        Column(
            "enabled",
            Boolean(create_constraint=True, name="enabled_bool"),
            nullable=False,
        ),
        Column("created_at", UtcTimestamp(), nullable=False),
        UniqueConstraint("graph_id", "revision"),
    )


def candidate_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("id", collated_text(26), primary_key=True),
        Column("graph_id", collated_text(26), nullable=False),
        Column("revision", Integer, nullable=False),
        ForeignKeyConstraint(
            ("graph_id", "revision"),
            ("graph_protection.graph_id", "graph_protection.revision"),
        ),
        Column("number", Integer, nullable=False),
        CheckConstraint("number > 0", name="positive_number"),
        _reference("author_id", "team_identity.id"),
        Column("created_at", UtcTimestamp(), nullable=False),
        _digest("content_digest"),
        _digest("ir_digest"),
        _digest("execution_contract_digest"),
        _digest("deployment_digest"),
        Column("source_digest", collated_text(64)),
        Column("ir", collated_text(CANDIDATE_BYTES), nullable=False),
        CheckConstraint(f"length(ir) BETWEEN 1 AND {CANDIDATE_BYTES}", name="ir_size"),
        UniqueConstraint("graph_id", "number"),
        UniqueConstraint("graph_id", "content_digest"),
    )
