from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer
from sqlalchemy.schema import SchemaItem

from kora.db.types import JsonDocument, UtcTimestamp, collated_text

STATE_ROTATION_REVISION = "state_rotation_fan_out_0050"


def _scope() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "namespace_id",
            collated_text(26),
            ForeignKey("namespace.id"),
            primary_key=True,
        ),
        Column("graph_id", collated_text(26), ForeignKey("graph.id"), primary_key=True),
        Column("last_run_id", collated_text(26), ForeignKey("run.id")),
        Column("updated_at", UtcTimestamp(), nullable=False),
    )


def _size(name: str, maximum: int) -> CheckConstraint:
    return CheckConstraint(
        f"length({name}) >= 1 AND length({name}) <= {maximum}", name=f"{name}_size"
    )


def rotation_elements() -> tuple[SchemaItem, ...]:
    return (
        *_scope(),
        Column("cursor_target_id", collated_text(64)),
        Column("last_selected_target_id", collated_text(64)),
        Column("selection_count", Integer, nullable=False),
        _size("cursor_target_id", 64),
        _size("last_selected_target_id", 64),
        CheckConstraint("selection_count >= 0", name="selection_count"),
    )


def state_elements() -> tuple[SchemaItem, ...]:
    return (
        *_scope(),
        Column("state_key", collated_text(64), primary_key=True),
        Column("entry_key", collated_text(256), primary_key=True),
        Column("value_json", JsonDocument(), nullable=False),
        Column("created_at", UtcTimestamp(), nullable=False),
        _size("state_key", 64),
        _size("entry_key", 256),
        CheckConstraint(
            "octet_length(CAST(value_json AS TEXT)) <= 65536", name="value_size"
        ),
    )


def item_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("run_id", collated_text(26), ForeignKey("run.id"), primary_key=True),
        Column(
            "fan_out_node_instance_id",
            collated_text(26),
            ForeignKey("node_instance.id"),
            primary_key=True,
        ),
        Column("item_index", Integer, primary_key=True),
        Column("state_key", collated_text(64)),
        Column("entry_key", collated_text(256)),
        _size("state_key", 64),
        _size("entry_key", 256),
        Column("item_digest", collated_text(64), nullable=False),
        Column("child_node_prefix", collated_text(2048), nullable=False),
        Column("status", collated_text(16), nullable=False),
        Column(
            "result_artifact_version_id",
            collated_text(26),
            ForeignKey("artifact_version.id"),
        ),
        Column("error_class", collated_text(64)),
        Column("attempts", Integer, nullable=False),
        Column("created_at", UtcTimestamp(), nullable=False),
        Column("updated_at", UtcTimestamp(), nullable=False),
        CheckConstraint("item_index >= 0 AND item_index < 64", name="item_index"),
        CheckConstraint("length(item_digest) = 64", name="digest_size"),
        _size("child_node_prefix", 2048),
        _size("error_class", 64),
        CheckConstraint("attempts >= 0", name="attempts"),
        CheckConstraint(
            "CAST(status AS TEXT) IN "
            "('pending', 'running', 'succeeded', 'failed', 'skipped')",
            name="status",
        ),
    )


TABLES = (
    ("graph_rotation_state", rotation_elements),
    ("graph_state_entry", state_elements),
    ("fan_out_item", item_elements),
)
