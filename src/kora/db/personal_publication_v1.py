from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.schema import SchemaItem

from kora.db.types import JsonDocument, UtcTimestamp, collated_text

PERSONAL_PUBLICATION_REVISION = "personal_publication_0049"

STATES = (
    "reserved",
    "branch_published",
    "published",
    "reconciled",
    "reused",
    "skipped",
    "failed",
    "uncertain",
)
DELIVERY = ("pending", "requested", "delivered", "failed")


def _domain(column: str, values: tuple[str, ...]) -> CheckConstraint:
    return CheckConstraint(f"CAST({column} AS TEXT) IN {values}", name=column)


def _owner(*, primary: bool = True) -> tuple[SchemaItem, ...]:
    return (
        Column(
            "run_id",
            collated_text(26),
            ForeignKey("run.id"),
            nullable=False,
            primary_key=primary,
        ),
        Column(
            "node_instance_id",
            collated_text(26),
            ForeignKey("node_instance.id"),
            nullable=False,
            primary_key=primary,
        ),
    )


def _timestamps() -> tuple[SchemaItem, ...]:
    return (
        Column("created_at", UtcTimestamp(), nullable=False),
        Column("updated_at", UtcTimestamp(), nullable=False),
    )


def _external() -> tuple[SchemaItem, ...]:
    return (
        Column("external_id", collated_text(64)),
        Column("external_url", collated_text(512)),
    )


def action_elements() -> tuple[SchemaItem, ...]:
    return (
        *_owner(),
        Column(
            "attempt_id", collated_text(26), ForeignKey("attempt.id"), nullable=False
        ),
        Column("reservation_id", collated_text(26), nullable=False, unique=True),
        Column("destination", collated_text(64), nullable=False),
        Column("provider", collated_text(32), nullable=False),
        Column("mode", collated_text(8), nullable=False),
        Column("dedup_key", collated_text(128)),
        Column("on_existing", collated_text(8), nullable=False),
        Column("intent_digest", collated_text(64), nullable=False),
        Column("state", collated_text(16), nullable=False),
        *_external(),
        Column("bound_commit_sha", collated_text(64)),
        Column("observed_head_sha", collated_text(64)),
        Column("branch_name", collated_text(128)),
        Column("action_document", JsonDocument(), nullable=False),
        *_timestamps(),
        _domain("mode", ("dry_run", "live")),
        _domain("state", STATES),
        _domain("on_existing", ("reuse", "skip", "fail")),
    )


def dedup_elements() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "namespace_id",
            collated_text(26),
            ForeignKey("namespace.id"),
            primary_key=True,
        ),
        Column("graph_id", collated_text(26), ForeignKey("graph.id"), primary_key=True),
        Column("destination", collated_text(64), primary_key=True),
        Column("dedup_key", collated_text(128), primary_key=True),
        Column(
            "latest_run_id", collated_text(26), ForeignKey("run.id"), nullable=False
        ),
        *_external(),
        Column("external_kind", collated_text(32), nullable=False),
        Column("observed_head_sha", collated_text(64)),
        Column("updated_at", UtcTimestamp(), nullable=False),
    )


def inbox_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("id", collated_text(26), primary_key=True),
        Column(
            "namespace_id",
            collated_text(26),
            ForeignKey("namespace.id"),
            nullable=False,
        ),
        *_owner(primary=False),
        Column("step", collated_text(2048), nullable=False),
        Column("kind", collated_text(32), nullable=False),
        Column("title", collated_text(256), nullable=False),
        Column("summary", collated_text(1024), nullable=False),
        Column("destination", collated_text(64), nullable=False),
        *_external(),
        Column("publication_status", collated_text(16), nullable=False),
        Column("notification_status", collated_text(16), nullable=False),
        Column("notification_detail", collated_text(256)),
        Column("status", collated_text(8), nullable=False),
        Column("acknowledged_at", UtcTimestamp()),
        *_timestamps(),
        UniqueConstraint(
            "run_id", "node_instance_id", "kind", name="uq_personal_inbox_publication"
        ),
        _domain("notification_status", ("none", *DELIVERY)),
        _domain("status", ("unread", "read")),
    )


def notification_elements() -> tuple[SchemaItem, ...]:
    return (
        *_owner(),
        Column("channel", collated_text(32), primary_key=True),
        Column("recipient", collated_text(39), primary_key=True),
        Column("state", collated_text(16), nullable=False),
        Column("attempts", Integer, nullable=False),
        Column("external_target_url", collated_text(512), nullable=False),
        Column("external_comment_url", collated_text(640)),
        Column("last_error", collated_text(128)),
        Column("next_attempt_at", UtcTimestamp()),
        *_timestamps(),
        _domain("state", DELIVERY),
        CheckConstraint("attempts >= 0", name="attempts"),
    )


TABLES = (
    ("personal_publication_action", action_elements),
    ("publication_dedup", dedup_elements),
    ("personal_inbox_item", inbox_elements),
    ("personal_notification_delivery", notification_elements),
)
