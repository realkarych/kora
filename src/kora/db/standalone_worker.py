from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from sqlalchemy import exists, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.bootstrap import DEFAULT_NAMESPACE, marker_loaded
from kora.db.connection import Dialect
from kora.db.identifiers import RANDOM_BITS, decode, encode, is_identifier
from kora.db.reads import TOKEN_COLUMNS, TokenRow, first_row
from kora.db.tables import (
    api_token,
    attempt,
    bootstrap_initialization,
    namespace,
    worker,
)
from kora.db.token_statements import REVOKED


class WorkerCredentialRefused(Exception):
    pass


@dataclass(frozen=True)
class WorkerAuthority:
    worker_id: str
    token_id: str
    namespace_id: str


@dataclass(frozen=True)
class WorkerIssuance:
    authority: WorkerAuthority
    created: bool


async def has_personal_authority(connection: AsyncConnection) -> bool:
    if await marker_loaded(connection):
        return True
    user = await connection.scalar(
        select(api_token.c.id).where(api_token.c.kind == "user").limit(1)
    )
    return user is not None


async def lock_postgresql_worker_token(
    connection: AsyncConnection, worker_id: str, token_id: str
) -> bool:
    previous = await connection.scalar(select(func.current_setting("lock_timeout")))
    await connection.scalar(select(func.set_config("lock_timeout", "1000ms", True)))
    identity = await connection.scalar(
        select(worker.c.id)
        .join(api_token, api_token.c.id == worker.c.token_id)
        .where(worker.c.id == worker_id, api_token.c.id == token_id)
        .with_for_update(read=True)
    )
    await connection.scalar(select(func.set_config("lock_timeout", previous, True)))
    return identity is not None


async def installation_authority(connection: AsyncConnection) -> WorkerAuthority:
    marker = bootstrap_initialization.c
    row = (
        await connection.execute(
            select(
                marker.namespace_id,
                marker.owner,
                marker.cli_token_id,
                marker.mcp_token_id,
            )
            .select_from(
                bootstrap_initialization.join(
                    namespace, marker.namespace_id == namespace.c.id
                )
            )
            .where(marker.singleton == 1, namespace.c.name == DEFAULT_NAMESPACE)
            .with_for_update()
        )
    ).one_or_none()
    if row is None or any(
        not isinstance(value, str) or not is_identifier(value) for value in row
    ):
        raise WorkerCredentialRefused
    namespace_id, owner, cli_id, mcp_id = row
    personal = await connection.scalar(
        select(func.count())
        .select_from(api_token)
        .where(
            api_token.c.id.in_((cli_id, mcp_id)),
            api_token.c.kind == "user",
            api_token.c.owner == owner,
            api_token.c.runtime.is_(None),
        )
    )
    if personal != 2:
        raise WorkerCredentialRefused
    prefix = (decode(namespace_id) >> RANDOM_BITS) << RANDOM_BITS

    def identifier(role: str) -> str:
        seed = f"kora.standalone.{role}:{namespace_id}:{owner}".encode("ascii")
        suffix = int.from_bytes(sha256(seed).digest()[: RANDOM_BITS // 8], "big")
        return encode(prefix | suffix)

    authority = WorkerAuthority(
        identifier("worker"), identifier("service"), namespace_id
    )
    if len({*row, authority.token_id, authority.worker_id}) != 6:
        raise WorkerCredentialRefused
    return authority


async def require_single_owner(
    connection: AsyncConnection, authority: WorkerAuthority
) -> bool:
    other_token = exists().where(
        api_token.c.owner == authority.worker_id,
        api_token.c.kind == "service",
        api_token.c.id != authority.token_id,
    )
    other_worker = exists().where(
        worker.c.token_id == authority.token_id,
        worker.c.id != authority.worker_id,
    )
    if await connection.scalar(select(other_token | other_worker)):
        raise WorkerCredentialRefused
    registered = (
        await connection.execute(
            select(worker.c.token_id, worker.c.runtime)
            .where(worker.c.id == authority.worker_id)
            .with_for_update()
        )
    ).one_or_none()
    if registered is None:
        return False
    if tuple(registered) != (authority.token_id, "local"):
        raise WorkerCredentialRefused
    return True


def require_service(row: TokenRow, authority: WorkerAuthority, now: datetime) -> None:
    grants = row.namespaces
    if (
        row.kind != "service"
        or row.owner != authority.worker_id
        or row.runtime != "local"
        or row.approve
        or row.platform
        or not isinstance(grants, list)
        or len(grants) != 1
        or not isinstance(grants[0], dict)
        or grants[0].keys() != {"namespace_id", "transcripts"}
        or grants[0]["namespace_id"] != authority.namespace_id
        or grants[0]["transcripts"] is not False
        or row.expires_at == REVOKED
        or (row.expires_at is not None and now >= row.expires_at)
    ):
        raise WorkerCredentialRefused


async def replace_worker_digest(
    connection: AsyncConnection,
    authority: WorkerAuthority,
    current_digest: str,
    new_digest: str,
    now: datetime,
) -> None:
    if current_digest == new_digest:
        raise WorkerCredentialRefused
    result = await connection.execute(
        update(api_token)
        .where(
            api_token.c.id == authority.token_id,
            api_token.c.kind == "service",
            api_token.c.owner == authority.worker_id,
            api_token.c.runtime == "local",
            api_token.c.digest == current_digest,
        )
        .values(digest=new_digest, updated_at=now)
        .returning(api_token.c.id)
    )
    if result.scalar_one_or_none() != authority.token_id:
        raise WorkerCredentialRefused


async def issue_worker_credential(
    connection: AsyncConnection, digest: str, clock: Callable[[], datetime]
) -> WorkerIssuance:
    authority = await installation_authority(connection)
    registered = await require_single_owner(connection, authority)
    row = await first_row(
        connection,
        TokenRow,
        select(*TOKEN_COLUMNS)
        .where(api_token.c.id == authority.token_id)
        .with_for_update(),
    )
    now = clock()
    if row is None:
        if registered:
            raise WorkerCredentialRefused
        await connection.execute(
            insert(api_token).values(
                id=authority.token_id,
                kind="service",
                digest=digest,
                owner=authority.worker_id,
                namespaces=[
                    {"namespace_id": authority.namespace_id, "transcripts": False}
                ],
                approve=False,
                platform=False,
                runtime="local",
                expires_at=None,
                created_at=now,
                updated_at=now,
            )
        )
    else:
        require_service(row, authority, now)
        await replace_worker_digest(connection, authority, row.digest, digest, now)
    return WorkerIssuance(authority, row is None)


async def read_attempt_status(
    connection: AsyncConnection, attempt_id: str
) -> str | None:
    """Return the persisted status of an attempt, if it exists."""
    status = await connection.scalar(
        select(attempt.c.status).where(attempt.c.id == attempt_id)
    )
    return status if type(status) is str else None


async def team_worker_authority_current(
    connection: AsyncConnection,
    dialect: Dialect,
    worker_id: str,
    namespace_id: str,
    runtime: str,
    incarnation_id: str,
    execution_domain_id: str,
    now: datetime,
    *,
    lock: bool,
) -> bool:
    """Verify the bound team worker's service token and optional registration row."""
    rows = (
        await connection.execute(
            select(*TOKEN_COLUMNS)
            .where(api_token.c.owner == worker_id, api_token.c.kind == "service")
            .limit(2)
        )
    ).all()
    if len(rows) != 1:
        return False
    row = TokenRow(*rows[0])
    if lock and dialect is Dialect.POSTGRESQL:
        if not await lock_postgresql_worker_token(connection, worker_id, row.id):
            registered_token = await connection.scalar(
                select(worker.c.token_id).where(worker.c.id == worker_id)
            )
            if registered_token is not None:
                return False
        refreshed = await first_row(
            connection,
            TokenRow,
            select(*TOKEN_COLUMNS)
            .where(api_token.c.id == row.id)
            .with_for_update(read=True),
        )
        if refreshed is None:
            return False
        row = refreshed
    grants = row.namespaces
    if (
        row.kind != "service"
        or row.owner != worker_id
        or row.runtime != runtime
        or row.approve
        or row.platform
        or not isinstance(grants, list)
        or len(grants) != 1
        or not isinstance(grants[0], dict)
        or grants[0].keys() != {"namespace_id", "transcripts"}
        or grants[0]["namespace_id"] != namespace_id
        or grants[0]["transcripts"] is not False
        or row.expires_at == REVOKED
        or (row.expires_at is not None and now >= row.expires_at)
    ):
        return False
    registered = (
        await connection.execute(
            select(
                worker.c.token_id,
                worker.c.runtime,
                worker.c.incarnation_id,
                worker.c.execution_domain_id,
            ).where(worker.c.id == worker_id)
        )
    ).one_or_none()
    if registered is None:
        return True
    return tuple(registered) == (row.id, runtime, incarnation_id, execution_domain_id)
