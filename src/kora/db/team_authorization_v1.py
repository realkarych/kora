from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.schema import SchemaItem

from kora.db.graph_preparation_v1 import ascii_predicate
from kora.db.identifiers import CROCKFORD_ALPHABET
from kora.db.types import POSTGRESQL, SQLITE, JsonDocument, UtcTimestamp, collated_text

TEAM_AUTHORIZATION_REVISION = "team_authorization_0036"
TEAM_OWNER_INDEX = "ix_team_token_owner_id"


def _reference(name: str, target: str) -> sa.Column[str]:
    return sa.Column(name, collated_text(26), sa.ForeignKey(target), nullable=False)


def _flag(name: str) -> sa.Column[bool]:
    return sa.Column(
        name,
        sa.Boolean(create_constraint=True, name=f"{name}_is_boolean"),
        nullable=False,
    )


def _audit() -> tuple[SchemaItem, ...]:
    return (
        sa.Column("created_at", UtcTimestamp(), nullable=False),
        sa.Column("updated_at", UtcTimestamp(), nullable=False),
    )


def _ascii(
    field: str, alphabet: str, width: str, leading: str | None = None
) -> tuple[sa.CheckConstraint, ...]:
    return tuple(
        sa.CheckConstraint(
            ascii_predicate(dialect, field, alphabet, width, leading),
            name=f"{field}_domain",
        ).ddl_if(dialect=dialect)
        for dialect in (SQLITE, POSTGRESQL)
    )


def _identity() -> tuple[SchemaItem, ...]:
    return (
        sa.Column("id", collated_text(26), primary_key=True),
        *_ascii("id", CROCKFORD_ALPHABET, "= 26", "0-7"),
    )


def _revision() -> tuple[SchemaItem, ...]:
    return (
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("revision BETWEEN 1 AND 2147483647", name="revision_domain"),
        sa.CheckConstraint(
            "typeof(revision) = 'integer'", name="revision_integer"
        ).ddl_if(dialect=SQLITE),
    )


def identity_elements() -> tuple[SchemaItem, ...]:
    return (
        *_identity(),
        sa.Column("issuer", collated_text(2048), nullable=False),
        sa.Column("subject", collated_text(255), nullable=False),
        _flag("enabled"),
        *_audit(),
        *_ascii("issuer", "!-~", "BETWEEN 1 AND 2048"),
        sa.CheckConstraint(
            "typeof(subject) = 'text' AND instr(subject, char(0)) = 0 "
            "AND length(subject) BETWEEN 1 AND 255 "
            "AND subject NOT GLOB ('*[^' || char(1) || '-' || char(127) || ']*')",
            name="subject_domain",
        ).ddl_if(dialect=SQLITE),
        sa.CheckConstraint(
            "octet_length(subject) BETWEEN 1 AND 255 "
            "AND length(subject) = octet_length(subject)",
            name="subject_domain",
        ).ddl_if(dialect=POSTGRESQL),
        sa.UniqueConstraint("issuer", "subject"),
    )


def membership_elements() -> tuple[SchemaItem, ...]:
    return (
        _reference("owner_id", "team_identity.id"),
        _reference("namespace_id", "namespace.id"),
        _flag("viewer"),
        _flag("operator"),
        _flag("editor"),
        _flag("admin"),
        _flag("transcripts"),
        _flag("approve"),
        *_audit(),
        sa.PrimaryKeyConstraint("owner_id", "namespace_id"),
    )


def token_elements() -> tuple[SchemaItem, ...]:
    return (
        *_identity(),
        _reference("owner_id", "team_identity.id"),
        sa.Column("purpose", collated_text(3), nullable=False),
        sa.Column("digest", collated_text(64), nullable=False),
        sa.Column("expires_at", UtcTimestamp(), nullable=False),
        sa.Column("revoked_at", UtcTimestamp(), nullable=True),
        *_audit(),
        *_ascii("digest", "0-9a-f", "= 64"),
        sa.CheckConstraint("purpose IN ('cli', 'mcp')", name="purpose"),
        sa.UniqueConstraint("digest"),
    )


def graph_account_revision_elements() -> tuple[SchemaItem, ...]:
    return (
        _reference("graph_id", "graph.id"),
        *_revision(),
        _flag("enabled"),
        sa.Column("permissions", JsonDocument(), nullable=False),
        *_audit(),
        sa.PrimaryKeyConstraint("graph_id", "revision"),
    )


def run_account_elements() -> tuple[SchemaItem, ...]:
    return (
        _reference("run_id", "run.id"),
        _reference("graph_id", "graph.id"),
        *_revision(),
        *_audit(),
        sa.PrimaryKeyConstraint("run_id"),
        sa.ForeignKeyConstraint(
            ["graph_id", "revision"],
            ["graph_account_revision.graph_id", "graph_account_revision.revision"],
        ),
    )


TABLES: tuple[tuple[str, Callable[[], tuple[SchemaItem, ...]]], ...] = (
    ("team_identity", identity_elements),
    ("team_membership", membership_elements),
    ("team_token", token_elements),
    ("graph_account_revision", graph_account_revision_elements),
    ("run_account", run_account_elements),
)
