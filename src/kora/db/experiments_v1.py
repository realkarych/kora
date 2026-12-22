from sqlalchemy import Column, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.schema import SchemaItem

from kora.db.types import UtcTimestamp, collated_text

EXPERIMENTS_REVISION = "team_experiments_0043"


def _ref(name: str, table: str, *, primary: bool = False) -> Column[str]:
    return Column(
        name,
        collated_text(26),
        ForeignKey(f"{table}.id"),
        primary_key=primary,
        nullable=False,
    )


def _text(name: str, size: int = 64) -> Column[str]:
    return Column(name, collated_text(size), nullable=False)


def series_elements() -> tuple[SchemaItem, ...]:
    return (
        _ref("id", "eval_plan", primary=True),
        _ref("graph_id", "graph"),
        Column("number", Integer, nullable=False),
        _text("prompt_digest"),
        _text("digest"),
        _text("document", 16384),
        _text("state", 16),
        Column("assigned", Integer, nullable=False),
        Column("sequence", Integer, nullable=False),
        Column("report", collated_text(16384)),
        Column("report_digest", collated_text(64)),
        UniqueConstraint("graph_id", "number"),
        UniqueConstraint("graph_id", "prompt_digest"),
    )


def ticket_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("id", collated_text(26), primary_key=True),
        _ref("series_id", "experiment"),
        Column("slot", Integer, nullable=False),
        _ref("run_id", "run"),
        _ref("actor_id", "team_identity"),
        _text("credential_id", 255),
        _text("ticket_digest"),
        _text("source_digest"),
        _text("arm", 1),
        Column("assigned_at", UtcTimestamp(), nullable=False),
        Column("evidence", collated_text(64)),
        UniqueConstraint("series_id", "slot"),
        UniqueConstraint("ticket_digest"),
        UniqueConstraint("run_id"),
    )


def action_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("key_digest", collated_text(64), primary_key=True),
        _ref("series_id", "experiment"),
        Column("number", Integer, nullable=False),
        _ref("actor_id", "team_identity"),
        _text("action", 16),
        _text("request_digest"),
        _text("receipt", 2048),
        _text("digest"),
        UniqueConstraint("series_id", "number"),
    )


TABLES = (
    ("experiment", series_elements),
    ("experiment_ticket", ticket_elements),
    ("experiment_action", action_elements),
)
