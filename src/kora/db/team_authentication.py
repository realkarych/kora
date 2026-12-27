import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import Column, Table, insert, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import is_identifier
from kora.db.tables import team_identity, team_membership, team_token
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.types import normalise_timestamp

TokenPurpose = Literal["cli", "mcp"]
MAX_MEMBERSHIPS = 10_000
TOKEN_PAGE_SIZE = 100
DIGEST = re.compile("[a-f0-9]{64}")


class TeamAuthorityInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("The team authority is invalid.")


@dataclass(frozen=True, slots=True)
class Membership:
    namespace_id: str
    viewer: bool
    operator: bool
    editor: bool
    admin: bool
    transcripts: bool
    approve: bool


@dataclass(frozen=True, slots=True, repr=False)
class CandidateAccess:
    issuer: str
    subject: str
    viewer: bool
    editor: bool
    transcripts: bool
    operator: bool
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TokenAuthority:
    token_id: str
    owner_id: str
    purpose: TokenPurpose
    expires_at: datetime
    grants: tuple[Membership, ...]


@dataclass(frozen=True, slots=True)
class ActiveToken:
    token_id: str
    purpose: TokenPurpose
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TokenRegistration:
    token_id: str
    purpose: TokenPurpose
    digest: str = field(repr=False)
    created_at: datetime
    expires_at: datetime


def _grants(rows: Sequence[RowMapping]) -> tuple[Membership, ...]:
    if len(rows) > MAX_MEMBERSHIPS:
        raise TeamAuthorityInvalid()
    grants = tuple(
        Membership(
            row["namespace_id"],
            row["viewer"],
            row["operator"],
            row["editor"],
            row["admin"],
            row["transcripts"],
            row["approve"],
        )
        for row in rows
        if row["namespace_id"] is not None
    )
    if any(
        type(g.namespace_id) is not str or not is_identifier(g.namespace_id)
        for g in grants
    ):
        raise TeamAuthorityInvalid()
    return grants


@dataclass(frozen=True, slots=True)
class TeamDirectory:
    identity: Table = team_identity
    membership: Table = team_membership
    token: Table = team_token

    async def require_schema(self, connection: AsyncConnection) -> None:
        if not await team_authorization_available(connection):
            raise TeamAuthorityInvalid()

    async def reviewer_expiry(
        self,
        connection: AsyncConnection,
        owner: str,
        namespace_id: str,
        token_id: str | None,
        *,
        lock: bool,
    ) -> datetime | None:
        return await self.access_expiry(
            connection, owner, namespace_id, token_id, "review", lock=lock
        )

    async def access_expiry(
        self,
        connection: AsyncConnection,
        owner: str,
        namespace_id: str,
        token_id: str | None,
        access: Literal["review", "cancel"],
        *,
        lock: bool,
    ) -> datetime | None:
        await self.require_schema(connection)
        person, grant, token = self.identity.c, self.membership.c, self.token.c
        source = self.identity.join(self.membership, grant.owner_id == person.id)
        if token_id is not None:
            source = source.join(self.token, token.owner_id == person.id)
        statement = (
            select(person.id if token_id is None else token.expires_at)
            .select_from(source)
            .where(
                person.id == owner,
                person.enabled.is_(True),
                grant.namespace_id == namespace_id,
                grant.viewer.is_(True),
                grant.operator.is_(True)
                if access == "cancel"
                else grant.transcripts.is_(True) & grant.approve.is_(True),
            )
        )
        if token_id is not None:
            statement = statement.where(
                token.id == token_id, token.revoked_at.is_(None)
            )
        if lock:
            statement = statement.with_for_update(read=True)
        value = await connection.scalar(statement)
        if value is None or await self._bounded_owner(connection, owner) != owner:
            return None
        if token_id is None:
            return datetime.max.replace(tzinfo=UTC)
        return value if isinstance(value, datetime) else None

    async def candidate_access(
        self,
        connection: AsyncConnection,
        owner: str,
        namespace_id: str,
        token_id: str | None,
        *,
        lock: bool,
    ) -> CandidateAccess | None:
        await self.require_schema(connection)
        person, grant, token = self.identity.c, self.membership.c, self.token.c
        source = self.identity.join(self.membership, grant.owner_id == person.id)
        if token_id is not None:
            source = source.join(self.token, token.owner_id == person.id)
        statement = (
            select(
                person.issuer,
                person.subject,
                grant.viewer,
                grant.editor,
                grant.transcripts,
                grant.operator,
                person.id if token_id is None else token.expires_at,
            )
            .select_from(source)
            .where(
                person.id == owner,
                person.enabled.is_(True),
                grant.namespace_id == namespace_id,
            )
        )
        if token_id is not None:
            statement = statement.where(
                token.id == token_id, token.revoked_at.is_(None)
            )
        if lock:
            statement = statement.with_for_update(read=True)
        row = (await connection.execute(statement)).one_or_none()
        if row is None or await self._bounded_owner(connection, owner) != owner:
            return None
        issuer, subject, viewer, editor, transcripts, operator, expiry = row
        if token_id is None:
            expiry = datetime.max.replace(tzinfo=UTC)
        if not isinstance(expiry, datetime):
            raise TeamAuthorityInvalid()
        return CandidateAccess(
            issuer, subject, viewer, editor, transcripts, operator, expiry
        )

    async def permits_mutation(
        self,
        connection: AsyncConnection,
        owner_id: str,
        token_id: str,
        namespace_id: str,
        role: Literal["editor", "operator", "admin"],
        clock: Callable[[], datetime],
        *,
        lock: bool,
    ) -> bool:
        await self.require_schema(connection)
        person, token, grant = self.identity.c, self.token.c, self.membership.c
        statement = (
            select(token.expires_at)
            .select_from(
                self.token.join(self.identity, token.owner_id == person.id).join(
                    self.membership, grant.owner_id == person.id
                )
            )
            .where(
                person.id == owner_id,
                person.enabled.is_(True),
                token.id == token_id,
                token.revoked_at.is_(None),
                grant.namespace_id == namespace_id,
                grant[role].is_(True),
            )
        )
        if lock:
            statement = statement.with_for_update(read=True)
        expires: object = await connection.scalar(statement)
        return (
            type(expires) is datetime
            and await self._bounded_owner(connection, owner_id) == owner_id
            and clock() < expires
        )

    async def permits_instance_admin(
        self,
        connection: AsyncConnection,
        owner_id: str,
        token_id: str,
        allowlist: frozenset[tuple[str, str]],
        clock: Callable[[], datetime],
        *,
        lock: bool,
    ) -> bool:
        await self.require_schema(connection)
        if not allowlist:
            return False
        person, token = self.identity.c, self.token.c
        statement = (
            select(person.issuer, person.subject, token.expires_at)
            .select_from(self.token.join(self.identity, token.owner_id == person.id))
            .where(
                person.id == owner_id,
                person.enabled.is_(True),
                token.id == token_id,
                token.revoked_at.is_(None),
            )
        )
        if lock:
            statement = statement.with_for_update(read=True)
        row = (await connection.execute(statement)).one_or_none()
        if (
            row is None
            or type(row[0]) is not str
            or type(row[1]) is not str
            or type(row[2]) is not datetime
        ):
            return False
        return (
            await self._bounded_owner(connection, owner_id) == owner_id
            and (row[0], row[1]) in allowlist
            and clock() < row[2]
        )

    async def permits_browser_start(
        self,
        connection: AsyncConnection,
        owner_id: str,
        namespace_id: str,
        *,
        lock: bool,
    ) -> bool:
        await self.require_schema(connection)
        person, grant = self.identity.c, self.membership.c
        statement = (
            select(person.id)
            .select_from(
                self.identity.join(self.membership, grant.owner_id == person.id)
            )
            .where(
                person.id == owner_id,
                person.enabled.is_(True),
                grant.namespace_id == namespace_id,
                grant.operator.is_(True),
            )
        )
        if lock:
            statement = statement.with_for_update(read=True)
        return (
            await self._bounded_owner(connection, await connection.scalar(statement))
            == owner_id
        )

    def _grant_columns(self) -> tuple[Column[object], ...]:
        grant = self.membership.c
        return (
            grant.namespace_id,
            grant.viewer,
            grant.operator,
            grant.editor,
            grant.admin,
            grant.transcripts,
            grant.approve,
        )

    async def owner(
        self, connection: AsyncConnection, issuer: str, subject: str
    ) -> str | None:
        person = self.identity.c
        statement = select(person.id).where(
            person.issuer == issuer,
            person.subject == subject,
            person.enabled.is_(True),
        )
        return await self._bounded_owner(connection, await connection.scalar(statement))

    async def _bounded_owner(
        self, connection: AsyncConnection, value: object
    ) -> str | None:
        if value is None:
            return None
        if type(value) is not str or not is_identifier(value):
            raise TeamAuthorityInvalid()
        membership = self.membership.c
        overflow = await connection.scalar(
            select(membership.namespace_id)
            .where(membership.owner_id == value)
            .offset(MAX_MEMBERSHIPS)
            .limit(1)
        )
        if overflow is not None:
            return None
        return value

    async def browser_grants(
        self, connection: AsyncConnection, owner_id: str
    ) -> tuple[Membership, ...] | None:
        person, grant = self.identity.c, self.membership.c
        statement = (
            select(*self._grant_columns())
            .select_from(
                self.identity.outerjoin(self.membership, grant.owner_id == person.id)
            )
            .where(person.id == owner_id, person.enabled.is_(True))
            .order_by(grant.namespace_id)
            .limit(MAX_MEMBERSHIPS + 1)
        )
        with await connection.execute(statement) as result:
            rows = result.mappings().all()
        return _grants(rows) if rows else None

    async def active_tokens(
        self,
        connection: AsyncConnection,
        owner_id: str,
        now: datetime,
        cursor: str | None,
    ) -> tuple[ActiveToken, ...] | None:
        person, token = self.identity.c, self.token.c
        owner = await connection.scalar(
            select(person.id).where(person.id == owner_id, person.enabled.is_(True))
        )
        if await self._bounded_owner(connection, owner) is None:
            return None
        statement = (
            select(token.id, token.purpose, token.created_at, token.expires_at)
            .where(
                token.owner_id == owner_id,
                token.revoked_at.is_(None),
                token.expires_at > now,
            )
            .order_by(token.id.desc())
            .limit(TOKEN_PAGE_SIZE + 1)
        )
        if cursor is not None:
            statement = statement.where(token.id < cursor)
        with await connection.execute(statement) as result:
            return tuple(
                ActiveToken(token_id, purpose, created, expires)
                for token_id, purpose, created, expires in result
            )

    async def register(
        self,
        connection: AsyncConnection,
        owner_id: str,
        registration: TokenRegistration,
    ) -> str | None:
        created = normalise_timestamp(registration.created_at)
        expires = normalise_timestamp(registration.expires_at)
        if (
            not is_identifier(registration.token_id)
            or registration.purpose not in ("cli", "mcp")
            or not DIGEST.fullmatch(registration.digest)
            or expires <= created
        ):
            raise TeamAuthorityInvalid()
        person = self.identity.c
        statement = (
            select(person.id)
            .where(person.id == owner_id, person.enabled.is_(True))
            .with_for_update()
        )
        value = await self._bounded_owner(
            connection, await connection.scalar(statement)
        )
        if value is None:
            return None
        await connection.execute(
            insert(self.token).values(
                id=registration.token_id,
                owner_id=value,
                purpose=registration.purpose,
                digest=registration.digest,
                expires_at=expires,
                revoked_at=None,
                created_at=created,
                updated_at=created,
            )
        )
        return value

    async def revoke(
        self,
        connection: AsyncConnection,
        token_id: str,
        now: datetime,
        *,
        owner_id: str | None,
    ) -> None:
        token = self.token.c
        statement = update(self.token).where(
            token.id == token_id, token.revoked_at.is_(None)
        )
        if owner_id is not None:
            statement = statement.where(token.owner_id == owner_id)
        await connection.execute(statement.values(revoked_at=now, updated_at=now))

    async def authority(
        self, connection: AsyncConnection, digest: str
    ) -> TokenAuthority | None:
        if not DIGEST.fullmatch(digest):
            return None
        person, token, grant = self.identity.c, self.token.c, self.membership.c
        statement = (
            select(
                token.id,
                token.owner_id,
                token.purpose,
                token.expires_at,
                *self._grant_columns(),
            )
            .select_from(
                self.token.join(self.identity, token.owner_id == person.id).outerjoin(
                    self.membership, grant.owner_id == person.id
                )
            )
            .where(
                token.digest == digest,
                token.revoked_at.is_(None),
                person.enabled.is_(True),
            )
            .order_by(grant.namespace_id)
            .limit(MAX_MEMBERSHIPS + 1)
        )
        with await connection.execute(statement) as result:
            rows = result.mappings().all()
        if not rows:
            return None
        first = rows[0]
        if (
            type(first["id"]) is not str
            or not is_identifier(first["id"])
            or type(first["owner_id"]) is not str
            or not is_identifier(first["owner_id"])
            or first["purpose"] not in ("cli", "mcp")
            or type(first["expires_at"]) is not datetime
        ):
            raise TeamAuthorityInvalid()
        return TokenAuthority(
            first["id"],
            first["owner_id"],
            first["purpose"],
            first["expires_at"],
            _grants(rows),
        )
