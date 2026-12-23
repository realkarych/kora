from sqlalchemy import Column, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.schema import SchemaItem

from kora.db.types import UtcTimestamp, collated_text

EVALUATIONS_REVISION = "team_evaluations_0042"


def _ref(name: str, table: str, *, optional: bool = False) -> Column[str]:
    return Column(name, collated_text(26), ForeignKey(f"{table}.id"), nullable=optional)


def _text(name: str, size: int = 64) -> Column[str]:
    return Column(name, collated_text(size), nullable=False)


def suite_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("graph_id", collated_text(26), ForeignKey("graph.id"), primary_key=True),
        Column("digest", collated_text(64), primary_key=True),
        _ref("author_id", "team_identity"),
    )


def plan_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("id", collated_text(26), primary_key=True),
        _ref("graph_id", "graph"),
        Column("number", Integer, nullable=False),
        Column(
            "revision", Integer, ForeignKey("graph_protection.revision"), nullable=False
        ),
        _ref("candidate_id", "release_candidate"),
        _ref("trial_id", "graph_version"),
        _text("digest"),
        _text("document", 65536),
        _text("state", 24),
        _ref("reviewer_id", "team_identity", optional=True),
        _ref("operator_id", "team_identity", optional=True),
        Column("credential_id", collated_text(255)),
        Column("started_at", UtcTimestamp()),
        Column("finished_at", UtcTimestamp()),
        Column("stop_reason", collated_text(24)),
        UniqueConstraint("graph_id", "number"),
        UniqueConstraint("candidate_id", "revision"),
    )


def job_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("graph_id", collated_text(26), ForeignKey("graph.id"), primary_key=True),
        _ref("plan_id", "eval_plan"),
    )


def observation_elements() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "plan_id", collated_text(26), ForeignKey("eval_plan.id"), primary_key=True
        ),
        Column("slot", Integer, primary_key=True, autoincrement=False),
        _ref("run_id", "run"),
        Column("evidence", collated_text(8192)),
        UniqueConstraint("run_id"),
    )


def action_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("graph_id", collated_text(26), ForeignKey("graph.id"), primary_key=True),
        Column("key", collated_text(64), primary_key=True),
        Column("number", Integer, nullable=False),
        _ref("plan_id", "eval_plan"),
        _ref("actor_id", "team_identity"),
        _text("action", 24),
        _text("request_digest"),
        _text("receipt", 4096),
        UniqueConstraint("graph_id", "number"),
        UniqueConstraint("plan_id", "action"),
    )


TABLES = (
    ("eval_suite", suite_elements),
    ("eval_plan", plan_elements),
    ("eval_job", job_elements),
    ("eval_observation", observation_elements),
    ("eval_action", action_elements),
)

RELEASE_INDEX = "ix_graph_version_released"
RELEASE_FILTER = "status <> 'trial'"
