from sqlalchemy import Boolean, CheckConstraint, Column, ForeignKey, Integer
from sqlalchemy.schema import SchemaItem

from kora.db.graph_preparation_v1 import ascii_predicate
from kora.db.types import POSTGRESQL, SQLITE, UtcTimestamp, collated_text

ATTEMPT_TRACES_REVISION = "attempt_traces_0044"
_AVAILABILITY = ("availability", "raw_output_availability", "turns_availability")
_COUNTS = (
    "source_bytes",
    "retained_bytes",
    "turn_count",
    "tool_call_count",
    "candidate_count",
)


def attempt_trace_elements() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "attempt_id", collated_text(26), ForeignKey("attempt.id"), primary_key=True
        ),
        Column("format_version", collated_text(16), nullable=False),
        *(Column(name, collated_text(11), nullable=False) for name in _AVAILABILITY),
        Column("blob_digest", collated_text(64)),
        Column("receipt", collated_text(8192)),
        Column("payload_state", collated_text(8), nullable=False, default="present"),
        *(Column(name, Integer) for name in _COUNTS),
        *(
            Column(
                name,
                Boolean(create_constraint=True, name=f"{name}_is_boolean"),
                nullable=False,
                default=False,
            )
            for name in ("masked", "truncated")
        ),
        Column("captured_at", UtcTimestamp(), nullable=False),
        CheckConstraint("format_version = 'attempt-trace/1'", name="format_version"),
        *(
            CheckConstraint(
                f"CAST({name} AS TEXT) IN "
                "('present', 'truncated', 'masked', 'unavailable')",
                name=name,
            )
            for name in _AVAILABILITY
        ),
        *(
            CheckConstraint(
                f"blob_digest IS NOT NULL OR {name} = 'unavailable'",
                name=f"{name}_content",
            )
            for name in _AVAILABILITY
        ),
        *(
            CheckConstraint(
                ascii_predicate(
                    dialect, "blob_digest", "0-9a-f", "= 64", nullable=dialect == SQLITE
                ),
                name="blob_digest_domain",
            ).ddl_if(dialect=dialect)
            for dialect in (SQLITE, POSTGRESQL)
        ),
        *(CheckConstraint(f"{name} >= 0", name=name) for name in _COUNTS),
        CheckConstraint("retained_bytes <= 262144", name="retained_limit"),
        CheckConstraint(
            " AND ".join(f"typeof({name}) = 'text'" for name in _AVAILABILITY),
            name="availability_text",
        ).ddl_if(dialect=SQLITE),
        CheckConstraint(
            " AND ".join(
                f"({name} IS NULL OR typeof({name}) = 'integer')" for name in _COUNTS
            ),
            name="integer_counts",
        ).ddl_if(dialect=SQLITE),
    )
