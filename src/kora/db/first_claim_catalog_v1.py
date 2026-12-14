from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.schema import SchemaItem, conv

from kora.db.graph_preparation_v1 import ascii_predicate
from kora.db.identifiers import CROCKFORD_ALPHABET
from kora.db.types import SQLITE

FIRST_CLAIM_CATALOG_REVISION = "first_claim_catalog_0035"
PROVIDERS = "first_claim_provider_selection"
RENDERER = "first_claim_renderer_behavior"
INSTALLATION = "first_claim_current_installation"
LAUNCH = "first_claim_verified_worker_launch"

PROVIDER_KEY = ("role", "selection_id", "selection_revision")
ROLES = ("runtime", "vcs", "harness")
MAX_SIGNED_64 = (1 << 63) - 1
MAX_UNSIGNED_32 = (1 << 32) - 1
MAX_SIGNED_32 = (1 << 31) - 1
MAX_DESCRIPTOR_BYTES = 16_384


def _check(table: str, field: str, predicate: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(predicate, name=conv(f"ck_{table}_{field}"))


def _ascii(
    table: str,
    field: str,
    width: int,
    alphabet: str,
    leading: str | None = None,
    *,
    exact: bool = False,
    nullable: bool = False,
) -> tuple[sa.Column[str], sa.CheckConstraint]:
    length = f"= {width}" if exact else f"BETWEEN 1 AND {width}"
    predicate = ascii_predicate(
        SQLITE, field, alphabet, length, leading, nullable=nullable
    )
    return (
        sa.Column(field, sa.String(width, collation="BINARY"), nullable=nullable),
        _check(table, field, predicate),
    )


def _ulid(
    table: str, field: str, *, nullable: bool = False
) -> tuple[sa.Column[str], sa.CheckConstraint]:
    return _ascii(
        table, field, 26, CROCKFORD_ALPHABET, "0-7", exact=True, nullable=nullable
    )


def _integer(
    table: str,
    field: str,
    minimum: int,
    maximum: int,
    *,
    nullable: bool = False,
) -> tuple[sa.Column[int], sa.CheckConstraint]:
    predicate = (
        f"typeof({field}) = 'integer' AND {field} BETWEEN {minimum} AND {maximum}"
    )
    if nullable:
        predicate = f"{field} IS NULL OR ({predicate})"
    return (
        sa.Column(field, sa.BigInteger(), nullable=nullable),
        _check(table, field, predicate),
    )


def _blob(
    table: str, field: str, width: int, *, exact: bool = False
) -> tuple[sa.Column[bytes], sa.CheckConstraint]:
    length = f"= {width}" if exact else f"BETWEEN 1 AND {width}"
    return (
        sa.Column(field, sa.LargeBinary(), nullable=False),
        _check(table, field, f"typeof({field}) = 'blob' AND length({field}) {length}"),
    )


def _provider_elements() -> tuple[SchemaItem, ...]:
    return (
        sa.Column("role", sa.String(7, collation="BINARY"), nullable=False),
        _check(PROVIDERS, "role", "role IN ('runtime', 'vcs', 'harness')"),
        *_ulid(PROVIDERS, "selection_id"),
        *_integer(PROVIDERS, "selection_revision", 1, MAX_SIGNED_64),
        *_ulid(PROVIDERS, "execution_domain_id"),
        *_ascii(PROVIDERS, "provider_name", 63, "a-z0-9_", "a-z"),
        *_ascii(PROVIDERS, "implementation_version", 64, " -~"),
        *_blob(PROVIDERS, "descriptor", MAX_DESCRIPTOR_BYTES),
        *_blob(PROVIDERS, "descriptor_sha256", 32, exact=True),
        sa.PrimaryKeyConstraint(*PROVIDER_KEY, name=f"pk_{PROVIDERS}"),
        sa.UniqueConstraint(
            *PROVIDER_KEY, "execution_domain_id", name=f"uq_{PROVIDERS}_domain"
        ),
    )


def _renderer_elements() -> tuple[SchemaItem, ...]:
    return (
        *_blob(RENDERER, "descriptor_sha256", 32, exact=True),
        *_blob(RENDERER, "descriptor", MAX_DESCRIPTOR_BYTES),
        sa.PrimaryKeyConstraint("descriptor_sha256", name=f"pk_{RENDERER}"),
    )


def _selection_reference(role: str) -> tuple[SchemaItem, ...]:
    role_field, selection, revision = tuple(f"{role}_{field}" for field in PROVIDER_KEY)
    optional = role == "harness"
    predicate = f"{role_field} = '{role}'"
    if optional:
        predicate = (
            f"({role_field} IS NULL AND {selection} IS NULL AND {revision} IS NULL)"
            f" OR ({role_field} IS NOT NULL AND {predicate}"
            f" AND {selection} IS NOT NULL AND {revision} IS NOT NULL)"
        )
    return (
        sa.Column(role_field, sa.String(7, collation="BINARY"), nullable=optional),
        _check(INSTALLATION, role_field, predicate),
        *_ulid(INSTALLATION, selection, nullable=optional),
        *_integer(INSTALLATION, revision, 1, MAX_SIGNED_64, nullable=optional),
        sa.ForeignKeyConstraint(
            (role_field, selection, revision, "execution_domain_id"),
            (
                *[f"{PROVIDERS}.{field}" for field in PROVIDER_KEY],
                f"{PROVIDERS}.execution_domain_id",
            ),
            name=f"fk_{INSTALLATION}_{role}",
        ),
    )


def _installation_elements() -> tuple[SchemaItem, ...]:
    return (
        *_ulid(INSTALLATION, "execution_domain_id"),
        *_integer(INSTALLATION, "generation", 1, MAX_SIGNED_64),
        *_blob(INSTALLATION, "host_id", 256),
        *_blob(INSTALLATION, "state_root_device", 8, exact=True),
        *_blob(INSTALLATION, "state_root_inode", 8, exact=True),
        *_integer(INSTALLATION, "state_root_owner_uid", 0, MAX_UNSIGNED_32),
        *(element for role in ROLES for element in _selection_reference(role)),
        *_blob(INSTALLATION, "renderer_behavior_sha256", 32, exact=True),
        sa.PrimaryKeyConstraint("execution_domain_id", name=f"pk_{INSTALLATION}"),
        sa.ForeignKeyConstraint(
            ("renderer_behavior_sha256",),
            (f"{RENDERER}.descriptor_sha256",),
            name=f"fk_{INSTALLATION}_renderer",
        ),
    )


def _launch_elements() -> tuple[SchemaItem, ...]:
    return (
        *_ascii(LAUNCH, "worker_id", 255, "!-~"),
        *_ascii(LAUNCH, "incarnation_id", 256, "!-~"),
        *_ulid(LAUNCH, "token_id"),
        *_ulid(LAUNCH, "execution_domain_id"),
        *_integer(LAUNCH, "generation", 1, MAX_SIGNED_64),
        *_blob(LAUNCH, "sqlite_main_device", 8, exact=True),
        *_blob(LAUNCH, "sqlite_main_inode", 8, exact=True),
        *_integer(LAUNCH, "sqlite_main_owner_uid", 0, MAX_UNSIGNED_32),
        *_blob(LAUNCH, "process_host_id", 256),
        *_blob(LAUNCH, "process_boot_id", 256),
        *_blob(LAUNCH, "process_pid_namespace", 256),
        *_integer(LAUNCH, "process_pid", 1, MAX_SIGNED_32),
        *_integer(LAUNCH, "process_start_time", 0, MAX_SIGNED_64),
        *_integer(LAUNCH, "process_leads_group", 0, 1),
        sa.PrimaryKeyConstraint("worker_id", "incarnation_id", name=f"pk_{LAUNCH}"),
        sa.ForeignKeyConstraint(
            ("worker_id", "incarnation_id"),
            ("worker_incarnation.worker_id", "worker_incarnation.incarnation_id"),
            name=f"fk_{LAUNCH}_incarnation",
        ),
    )


TABLES: tuple[tuple[str, Callable[[], tuple[SchemaItem, ...]]], ...] = (
    (PROVIDERS, _provider_elements),
    (RENDERER, _renderer_elements),
    (INSTALLATION, _installation_elements),
    (LAUNCH, _launch_elements),
)
CATALOG_TABLE_NAMES: tuple[str, ...] = tuple(name for name, _ in TABLES)
