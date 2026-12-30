from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    LargeBinary,
    UniqueConstraint,
)
from sqlalchemy.schema import SchemaItem

from kora.db.graph_preparation_v1 import ascii_predicate
from kora.db.types import POSTGRESQL, SQLITE, UtcTimestamp, collated_text

ATTEMPT_PATCHES_REVISION = "attempt_patches_0047"
PATCH_BYTES = 8_388_608
CHUNK_BYTES = 196_608
HASH_BYTES = 32
INDEX_BYTES = ((PATCH_BYTES + CHUNK_BYTES - 1) // CHUNK_BYTES) * HASH_BYTES
DUE_INDEX = "ix_attempt_patch_due"
DUE_COLUMNS = ("namespace_id", "next_check_at", "attempt_id")


def attempt_patch_elements() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "attempt_id", collated_text(26), ForeignKey("attempt.id"), primary_key=True
        ),
        Column("run_id", collated_text(26), ForeignKey("run.id"), nullable=False),
        Column(
            "namespace_id",
            collated_text(26),
            ForeignKey("namespace.id"),
            nullable=False,
        ),
        Column("base_rev", collated_text(64), nullable=False),
        Column("size_bytes", Integer, nullable=False),
        Column("sha256", collated_text(64), nullable=False),
        Column("stored", Boolean, nullable=False),
        Column("next_check_at", UtcTimestamp()),
        UniqueConstraint("run_id", "attempt_id"),
        CheckConstraint(
            ascii_predicate(SQLITE, "base_rev", "0-9a-f", "IN (40, 64)"),
            name="base_rev_domain",
        ).ddl_if(dialect=SQLITE),
        CheckConstraint("base_rev !~ '[^0-9a-f]'", name="base_rev_domain").ddl_if(
            dialect=POSTGRESQL
        ),
        CheckConstraint(
            "octet_length(base_rev) IN (40, 64)", name="base_rev_size"
        ).ddl_if(dialect=POSTGRESQL),
        *(
            CheckConstraint(
                ascii_predicate(dialect, "sha256", "0-9a-f", "= 64"),
                name="sha256_domain",
            ).ddl_if(dialect=dialect)
            for name, width in (("base_rev", "IN (40, 64)"), ("sha256", "= 64"))
            for dialect in (SQLITE, POSTGRESQL)
        ),
        CheckConstraint(f"size_bytes BETWEEN 0 AND {PATCH_BYTES}", name="size_domain"),
        CheckConstraint("stored OR next_check_at IS NULL", name="scheduled"),
        CheckConstraint(
            "typeof(size_bytes) = 'integer' AND stored IN (0, 1)", name="types"
        ).ddl_if(dialect=SQLITE),
    )


def attempt_patch_payload_elements() -> tuple[SchemaItem, ...]:
    return (
        Column(
            "attempt_id",
            collated_text(26),
            ForeignKey("attempt_patch.attempt_id"),
            primary_key=True,
        ),
        Column("page_hashes", LargeBinary(), nullable=False),
        Column("payload", LargeBinary(), nullable=False),
        CheckConstraint(
            "typeof(payload) = 'blob' AND typeof(page_hashes) = 'blob'",
            name="binary",
        ).ddl_if(dialect=SQLITE),
        CheckConstraint(
            f"length(page_hashes) BETWEEN {HASH_BYTES} AND {INDEX_BYTES}",
            name="hashes_size",
        ),
        CheckConstraint(f"length(payload) <= {PATCH_BYTES}", name="size"),
    )
