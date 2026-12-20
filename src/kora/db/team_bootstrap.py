import enum
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db import DB_COMPONENT, DB_LOGGER_NAME, TEAM_BOOTSTRAP_COMPLETED
from kora.db.bootstrap import (
    DEFAULT_POLICY,
    CredentialSource,
    default_credential,
    digest_of,
    take_credential,
)
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, Dialect
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.native_values import NAMESPACE_POLICY_NATIVE_LIMIT, native_value_bound
from kora.db.reads import TOKEN_COLUMNS, TokenRow, first_row
from kora.db.standalone_worker import has_personal_authority
from kora.db.tables import (
    api_token,
    namespace,
    team_identity,
    team_membership,
    worker,
)
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.token_statements import REVOKED
from kora.db.types import normalise_timestamp
from kora.observability import current_diagnostics

NAMESPACE_NAME: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
WORKER_FIELD: re.Pattern[str] = re.compile(r"^[\x21-\x7e]{1,255}$")
Clock = Callable[[], datetime]
Randomness = Callable[[int], bytes]


class TeamBootstrapOutcome(enum.StrEnum):
    INITIALIZED = "initialized"
    ALREADY_INITIALIZED = "already_initialized"
    REFUSED = "refused"


class TeamBootstrapInputError(ValueError):
    pass


class TeamBootstrapRefused(Exception):
    def __init__(self) -> None:
        super().__init__("team bootstrap was refused")


class WorkerTokenRefused(Exception):
    def __init__(self) -> None:
        super().__init__("worker token issuance was refused")


@dataclass(frozen=True, slots=True)
class WorkerTokenIssuance:
    token_id: str
    worker_id: str
    namespace: str
    runtime: str
    rotated: bool
    token: str = field(repr=False)


def validate_namespace_name(value: str) -> str:
    if type(value) is not str or NAMESPACE_NAME.fullmatch(value) is None:
        raise TeamBootstrapInputError("invalid namespace name")
    return value


def validate_issuer(value: str) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 2048
        or not value.startswith("https://")
        or not value.isascii()
        or any(char in value for char in "?#\\")
        or not value.isprintable()
        or any(char.isspace() for char in value)
    ):
        raise TeamBootstrapInputError("invalid issuer")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise TeamBootstrapInputError("invalid issuer") from None
    if (
        not parsed.hostname
        or parsed.username is not None
        or port == 0
        or parsed.netloc.endswith(":")
    ):
        raise TeamBootstrapInputError("invalid issuer")
    return value


def validate_subject(value: str) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 255
        or "\x00" in value
        or not value.isascii()
    ):
        raise TeamBootstrapInputError("invalid subject")
    return value


def validate_worker_field(value: str, label: str) -> str:
    if type(value) is not str or WORKER_FIELD.fullmatch(value) is None:
        raise TeamBootstrapInputError(f"invalid {label}")
    return value


def _emit_bootstrap(outcome: TeamBootstrapOutcome) -> TeamBootstrapOutcome:
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(DB_COMPONENT, name=DB_LOGGER_NAME).emit(
            TEAM_BOOTSTRAP_COMPLETED, outcome=outcome.value
        )
    return outcome


async def _lock_team_registry(connection: AsyncConnection, dialect: Dialect) -> None:
    if dialect is not Dialect.POSTGRESQL:
        return
    await connection.execute(text("LOCK TABLE namespace IN SHARE ROW EXCLUSIVE MODE"))
    await connection.execute(text("LOCK TABLE api_token IN SHARE ROW EXCLUSIVE MODE"))
    await connection.execute(
        text("LOCK TABLE bootstrap_initialization IN SHARE ROW EXCLUSIVE MODE")
    )
    await connection.execute(
        text("LOCK TABLE team_identity IN SHARE ROW EXCLUSIVE MODE")
    )
    await connection.execute(
        text("LOCK TABLE team_membership IN SHARE ROW EXCLUSIVE MODE")
    )


async def _lock_worker_registry(connection: AsyncConnection, dialect: Dialect) -> None:
    if dialect is not Dialect.POSTGRESQL:
        return
    await connection.execute(text("LOCK TABLE namespace IN SHARE ROW EXCLUSIVE MODE"))
    await connection.execute(text("LOCK TABLE api_token IN SHARE ROW EXCLUSIVE MODE"))
    await connection.execute(
        text("LOCK TABLE bootstrap_initialization IN SHARE ROW EXCLUSIVE MODE")
    )
    await connection.execute(text("LOCK TABLE worker IN SHARE ROW EXCLUSIVE MODE"))


async def _persist_team_bootstrap(
    connection: AsyncConnection,
    dialect: Dialect,
    namespace_name: str,
    issuer: str,
    subject: str,
    clock: Clock,
    randomness: Randomness,
) -> TeamBootstrapOutcome:
    if not await team_authorization_available(connection):
        raise TeamBootstrapRefused()
    await _lock_team_registry(connection, dialect)
    if not await team_authorization_available(connection):
        raise TeamBootstrapRefused()
    if await has_personal_authority(connection):
        raise TeamBootstrapRefused()
    existing_ns = (
        await connection.execute(select(namespace.c.id, namespace.c.name).limit(2))
    ).all()
    existing_id = (
        await connection.execute(
            select(
                team_identity.c.id,
                team_identity.c.issuer,
                team_identity.c.subject,
                team_identity.c.enabled,
            ).limit(2)
        )
    ).all()
    existing_grant = (
        await connection.execute(
            select(
                team_membership.c.owner_id,
                team_membership.c.namespace_id,
                team_membership.c.viewer,
                team_membership.c.operator,
                team_membership.c.editor,
                team_membership.c.admin,
                team_membership.c.transcripts,
                team_membership.c.approve,
            ).limit(2)
        )
    ).all()
    if not existing_ns and not existing_id and not existing_grant:
        if native_value_bound(DEFAULT_POLICY) > NAMESPACE_POLICY_NATIVE_LIMIT:
            raise TeamBootstrapRefused()
        now = normalise_timestamp(clock())
        generator = IdentifierGenerator(lambda: now, randomness)
        namespace_id = generator.new()
        owner_id = generator.new()
        if namespace_id == owner_id:
            raise TeamBootstrapRefused()
        await connection.execute(
            insert(namespace).values(
                id=namespace_id,
                name=namespace_name,
                policy_revision=1,
                policy=DEFAULT_POLICY,
                created_at=now,
                updated_at=now,
            )
        )
        await connection.execute(
            insert(team_identity).values(
                id=owner_id,
                issuer=issuer,
                subject=subject,
                enabled=True,
                created_at=now,
                updated_at=now,
            )
        )
        await connection.execute(
            insert(team_membership).values(
                owner_id=owner_id,
                namespace_id=namespace_id,
                viewer=True,
                operator=True,
                editor=True,
                admin=True,
                transcripts=True,
                approve=False,
                created_at=now,
                updated_at=now,
            )
        )
        return TeamBootstrapOutcome.INITIALIZED
    if (
        len(existing_ns) == 1
        and len(existing_id) == 1
        and len(existing_grant) == 1
        and existing_ns[0][1] == namespace_name
        and existing_id[0][1] == issuer
        and existing_id[0][2] == subject
        and existing_id[0][3] is True
        and tuple(existing_grant[0])
        == (
            existing_id[0][0],
            existing_ns[0][0],
            True,
            True,
            True,
            True,
            True,
            False,
        )
    ):
        return TeamBootstrapOutcome.ALREADY_INITIALIZED
    raise TeamBootstrapRefused()


async def bootstrap_team(
    database: Database,
    namespace_name: str,
    issuer: str,
    subject: str,
    clock: Clock,
    randomness: Randomness = secrets.token_bytes,
) -> TeamBootstrapOutcome:
    """Create the initial team namespace, admin identity, and membership."""
    ns = validate_namespace_name(namespace_name)
    iss = validate_issuer(issuer)
    sub = validate_subject(subject)
    try:
        outcome = await database.run(
            lambda connection: _persist_team_bootstrap(
                connection, database.dialect, ns, iss, sub, clock, randomness
            )
        )
    except (
        TeamBootstrapRefused,
        ClaimSourcesRejected,
        IntegrityError,
        OperationalError,
        ProgrammingError,
    ):
        return _emit_bootstrap(TeamBootstrapOutcome.REFUSED)
    return _emit_bootstrap(outcome)


def _matches_worker_token(
    row: TokenRow, worker_id: str, namespace_id: str, runtime: str
) -> bool:
    grants = row.namespaces
    return (
        row.kind == "service"
        and row.owner == worker_id
        and row.runtime == runtime
        and row.approve is False
        and row.platform is False
        and isinstance(grants, list)
        and len(grants) == 1
        and isinstance(grants[0], dict)
        and grants[0].keys() == {"namespace_id", "transcripts"}
        and grants[0]["namespace_id"] == namespace_id
        and grants[0]["transcripts"] is False
    )


async def _persist_worker_token(
    connection: AsyncConnection,
    dialect: Dialect,
    worker_id: str,
    namespace_name: str,
    runtime: str,
    digest: str,
    rotate: bool,
    clock: Clock,
    randomness: Randomness,
) -> tuple[str, bool]:
    if not await team_authorization_available(connection):
        raise WorkerTokenRefused()
    await _lock_worker_registry(connection, dialect)
    if not await team_authorization_available(connection):
        raise WorkerTokenRefused()
    if await has_personal_authority(connection):
        raise WorkerTokenRefused()
    namespace_id = await connection.scalar(
        select(namespace.c.id).where(namespace.c.name == namespace_name)
    )
    if type(namespace_id) is not str or not is_identifier(namespace_id):
        raise WorkerTokenRefused()
    existing_ids = (
        (
            await connection.execute(
                select(api_token.c.id)
                .where(api_token.c.owner == worker_id)
                .limit(2)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    worker_row = (
        await connection.execute(
            select(worker.c.token_id, worker.c.runtime)
            .where(worker.c.id == worker_id)
            .with_for_update()
        )
    ).one_or_none()
    now = normalise_timestamp(clock())
    if not existing_ids:
        if rotate or worker_row is not None:
            raise WorkerTokenRefused()
        token_id = IdentifierGenerator(lambda: now, randomness).new()
        await connection.execute(
            insert(api_token).values(
                id=token_id,
                kind="service",
                digest=digest,
                owner=worker_id,
                namespaces=[{"namespace_id": namespace_id, "transcripts": False}],
                approve=False,
                platform=False,
                runtime=runtime,
                expires_at=None,
                created_at=now,
                updated_at=now,
            )
        )
        return token_id, False
    if len(existing_ids) != 1 or not rotate:
        raise WorkerTokenRefused()
    row = await first_row(
        connection,
        TokenRow,
        select(*TOKEN_COLUMNS)
        .where(api_token.c.id == existing_ids[0])
        .with_for_update(),
    )
    if (
        row is None
        or not _matches_worker_token(row, worker_id, namespace_id, runtime)
        or row.expires_at == REVOKED
        or (row.expires_at is not None and now >= row.expires_at)
    ):
        raise WorkerTokenRefused()
    if row.digest == digest:
        raise WorkerTokenRefused()
    other_worker = await connection.scalar(
        select(worker.c.id)
        .where(worker.c.token_id == row.id, worker.c.id != worker_id)
        .limit(1)
    )
    if other_worker is not None:
        raise WorkerTokenRefused()
    if worker_row is not None and (worker_row[0] != row.id or worker_row[1] != runtime):
        raise WorkerTokenRefused()
    result = await connection.execute(
        update(api_token)
        .where(
            api_token.c.id == row.id,
            api_token.c.kind == "service",
            api_token.c.owner == worker_id,
            api_token.c.runtime == runtime,
            api_token.c.digest == row.digest,
        )
        .values(digest=digest, expires_at=None, updated_at=now)
        .returning(api_token.c.id)
    )
    if result.scalar_one_or_none() != row.id:
        raise WorkerTokenRefused()
    return row.id, True


async def issue_worker_token(
    database: Database,
    worker_id: str,
    namespace_name: str,
    runtime: str,
    clock: Clock,
    *,
    rotate: bool = False,
    randomness: Randomness = secrets.token_bytes,
    credential_source: CredentialSource = default_credential,
) -> WorkerTokenIssuance:
    """Create or rotate a single namespace-scoped service token for a worker."""
    checked_worker = validate_worker_field(worker_id, "worker id")
    checked_ns = validate_namespace_name(namespace_name)
    checked_runtime = validate_worker_field(runtime, "runtime")
    raw_token = take_credential(credential_source)
    digest = digest_of(raw_token)
    try:
        token_id, rotated = await database.run(
            lambda connection: _persist_worker_token(
                connection,
                database.dialect,
                checked_worker,
                checked_ns,
                checked_runtime,
                digest,
                rotate,
                clock,
                randomness,
            )
        )
    except (
        ClaimSourcesRejected,
        IntegrityError,
        OperationalError,
        ProgrammingError,
    ):
        raise WorkerTokenRefused() from None
    return WorkerTokenIssuance(
        token_id=token_id,
        worker_id=checked_worker,
        namespace=checked_ns,
        runtime=checked_runtime,
        rotated=rotated,
        token=raw_token,
    )
