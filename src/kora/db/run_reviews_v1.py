from sqlalchemy import Column, ForeignKey
from sqlalchemy.schema import SchemaItem

from kora.db.types import UtcTimestamp, collated_text

RUN_REVIEWS_REVISION = "run_reviews_0045"


def run_review_elements() -> tuple[SchemaItem, ...]:
    return (
        Column("run_id", collated_text(26), ForeignKey("run.id"), primary_key=True),
        Column("request_key", collated_text(64), primary_key=True),
        Column("request_digest", collated_text(64), nullable=False),
        Column("created_at", UtcTimestamp(), nullable=False),
        Column("expires_at", UtcTimestamp()),
        Column("document", collated_text(65536)),
    )
