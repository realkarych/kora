import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import (
    and_,
    bindparam,
    case,
    delete,
    exists,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.attempt_patches_v1 import CHUNK_BYTES, HASH_BYTES, PATCH_BYTES
from kora.db.identifiers import is_identifier
from kora.db.retention import RetentionSnapshotError
from kora.db.retention_reads import PayloadRetention, read_payload_retentions
from kora.db.tables import (
    attempt,
    attempt_patch,
    attempt_patch_payload,
    node_instance,
    run,
)
from kora.db.transactions import writer_transaction
from kora.db.types import POSTGRESQL, normalise_timestamp

PATCH_LIMIT = 512
EXPIRY_BATCH = 16
RECHECK = timedelta(seconds=30)
_NODE_PATH = re.compile(
    r"[a-z][a-z0-9_]{0,63}(?:@[1-9][0-9]{0,2}\.[a-z][a-z0-9_]{0,63})?"
)
_PATCH = attempt_patch.c
_DATA = attempt_patch_payload.c
_ATTEMPTS = attempt.join(
    node_instance, attempt.c.node_instance_id == node_instance.c.id
).join(run, node_instance.c.run_id == run.c.id)
_OWNER = (
    attempt.c.id == _PATCH.attempt_id,
    attempt.c.status == "succeeded",
    run.c.id == _PATCH.run_id,
    run.c.namespace_id == _PATCH.namespace_id,
)


def _identity(value: object) -> str:
    if not isinstance(value, str) or not is_identifier(value):
        raise ValueError("invalid patch identity")
    return value


def _metadata(base_rev: object, size_bytes: object, sha256: object) -> None:
    if (
        not isinstance(base_rev, str)
        or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", base_rev)
        or type(size_bytes) is not int
        or not 0 <= size_bytes <= PATCH_BYTES
        or not isinstance(sha256, str)
        or not re.fullmatch("[0-9a-f]{64}", sha256)
        or (size_bytes == 0) != (sha256 == hashlib.sha256(b"").hexdigest())
    ):
        raise ValueError("invalid patch metadata")


@dataclass(frozen=True)
class PatchRecord:
    attempt_id: str
    node_path: str
    base_rev: str
    size_bytes: int
    sha256: str
    stored: bool
    present: bool

    def __post_init__(self) -> None:
        _identity(self.attempt_id)
        _metadata(self.base_rev, self.size_bytes, self.sha256)
        if (
            type(self.node_path) is not str
            or not _NODE_PATH.fullmatch(self.node_path)
            or type(self.stored) is not bool
            or type(self.present) is not bool
            or (self.present and not self.stored)
        ):
            raise ValueError("invalid patch record")


def _hashes(payload: object, size_bytes: int, sha256: str) -> bytes:
    if (
        not isinstance(payload, bytes)
        or len(payload) != size_bytes
        or hashlib.sha256(payload).hexdigest() != sha256
    ):
        raise ValueError("invalid patch payload")
    view = memoryview(payload)
    return b"".join(
        hashlib.sha256(view[offset : offset + CHUNK_BYTES]).digest()
        for offset in range(0, max(1, size_bytes), CHUNK_BYTES)
    )


async def save_patch(
    connection: AsyncConnection,
    attempt_id: str,
    *,
    base_rev: str,
    size_bytes: int,
    sha256: str,
    payload: bytes | None,
    now: datetime,
) -> None:
    writer_transaction(connection).require_active()
    now = normalise_timestamp(now)
    _identity(attempt_id)
    _metadata(base_rev, size_bytes, sha256)
    hashes = None if payload is None else _hashes(payload, size_bytes, sha256)
    query = (
        select(
            case((func.octet_length(run.c.id) <= 52, run.c.id)),
            case((func.octet_length(run.c.namespace_id) <= 52, run.c.namespace_id)),
        )
        .select_from(_ATTEMPTS)
        .where(
            attempt.c.id == attempt_id,
            attempt.c.status == "succeeded",
        )
        .with_for_update(of=attempt)
    )
    scope = (await connection.execute(query)).one_or_none()
    if scope is None:
        raise ValueError("attempt cannot accept a patch")
    create = postgres_insert if connection.dialect.name == POSTGRESQL else sqlite_insert
    statement = (
        create(attempt_patch)
        .values(
            attempt_id=attempt_id,
            run_id=_identity(scope[0]),
            namespace_id=_identity(scope[1]),
            base_rev=base_rev,
            size_bytes=size_bytes,
            sha256=sha256,
            stored=payload is not None,
            next_check_at=now if payload is not None else None,
        )
        .on_conflict_do_nothing()
        .returning(_PATCH.attempt_id)
    )
    if await connection.scalar(statement) != attempt_id:
        raise ValueError("attempt cannot accept a second patch")
    if payload is not None:
        await connection.execute(
            insert(attempt_patch_payload).values(
                attempt_id=attempt_id,
                page_hashes=hashes,
                payload=payload,
            )
        )


async def read_patches(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    attempt_id: str | None = None,
) -> tuple[PatchRecord, ...]:
    path = node_instance.c.node_path
    query = (
        select(
            case((func.octet_length(_PATCH.attempt_id) <= 52, _PATCH.attempt_id)),
            case((func.octet_length(path) <= 266, path)),
            case((func.octet_length(_PATCH.base_rev) <= 128, _PATCH.base_rev)),
            case((_PATCH.size_bytes.between(0, PATCH_BYTES), _PATCH.size_bytes)),
            case((func.octet_length(_PATCH.sha256) <= 128, _PATCH.sha256)),
            case((_PATCH.stored.in_((True, False)), _PATCH.stored)),
            exists(1).where(_DATA.attempt_id == _PATCH.attempt_id),
        )
        .select_from(attempt_patch.join(_ATTEMPTS, and_(*_OWNER)))
        .where(
            _PATCH.namespace_id == _identity(namespace_id),
            _PATCH.run_id == _identity(run_id),
        )
        .order_by(_PATCH.attempt_id)
        .limit(PATCH_LIMIT + 1)
    )
    if attempt_id is not None:
        query = query.where(_PATCH.attempt_id == _identity(attempt_id))
    rows = (await connection.execute(query)).all()
    if len(rows) > PATCH_LIMIT:
        raise ValueError("too many attempt patches")
    return tuple(PatchRecord(*row) for row in rows)


async def read_patch_chunk(
    connection: AsyncConnection, record: PatchRecord, offset: int
) -> bytes:
    if (
        not record.present
        or type(offset) is not int
        or not 0 <= offset < max(1, record.size_bytes)
        or offset % CHUNK_BYTES
    ):
        raise ValueError("invalid patch page")
    page = offset // CHUNK_BYTES
    size = min(CHUNK_BYTES, record.size_bytes - offset)
    pages = max(1, (record.size_bytes + CHUNK_BYTES - 1) // CHUNK_BYTES)
    query = (
        select(
            func.substr(_DATA.payload, offset + 1, CHUNK_BYTES),
            func.substr(_DATA.page_hashes, page * HASH_BYTES + 1, HASH_BYTES),
        )
        .select_from(attempt_patch_payload.join(attempt_patch))
        .where(
            _PATCH.attempt_id == record.attempt_id,
            _PATCH.base_rev == record.base_rev,
            _PATCH.size_bytes == record.size_bytes,
            _PATCH.sha256 == record.sha256,
            _PATCH.stored.is_(True),
            exists(1)
            .select_from(_ATTEMPTS)
            .where(*_OWNER, node_instance.c.node_path == record.node_path),
            func.length(_DATA.payload) == record.size_bytes,
            func.length(_DATA.page_hashes) == pages * HASH_BYTES,
        )
    )
    row = (await connection.execute(query)).one_or_none()
    if row is None:
        raise ValueError("patch payload unavailable")
    chunk, digest = row
    if (
        not isinstance(chunk, bytes)
        or len(chunk) != size
        or hashlib.sha256(chunk).digest() != digest
    ):
        raise ValueError("invalid patch page")
    return chunk


def _deadline(retention: PayloadRetention) -> datetime | None:
    policy = retention.policy
    deadlines: list[datetime] = []
    for period in (policy.artifact_payloads, policy.transcripts):
        if period != "forever" and len(period) <= 8:
            try:
                deadlines.append(
                    retention.finished_at + timedelta(days=int(period[:-1]))
                )
            except OverflowError:
                continue
    return min(deadlines, default=None)


async def _policies(
    connection: AsyncConnection, namespace_id: str, run_ids: set[str]
) -> dict[str, PayloadRetention]:
    try:
        return await read_payload_retentions(connection, namespace_id, run_ids)
    except RetentionSnapshotError:
        valid: dict[str, PayloadRetention] = {}
        for run_id in run_ids:
            try:
                valid.update(
                    await read_payload_retentions(connection, namespace_id, {run_id})
                )
            except RetentionSnapshotError:
                continue
        return valid


async def patches_due(
    connection: AsyncConnection, namespace_id: str, now: datetime
) -> bool:
    query = select(
        exists().where(
            _PATCH.namespace_id == _identity(namespace_id),
            _PATCH.next_check_at <= normalise_timestamp(now),
        )
    )
    return bool(await connection.scalar(query))


async def expire_patches(
    connection: AsyncConnection, namespace_id: str, now: datetime
) -> int:
    writer_transaction(connection).require_active()
    now = normalise_timestamp(now)
    query = (
        select(
            case((func.octet_length(_PATCH.attempt_id) <= 52, _PATCH.attempt_id)),
            case((func.octet_length(_PATCH.run_id) <= 52, _PATCH.run_id)),
            exists(1).select_from(_ATTEMPTS).where(*_OWNER),
        )
        .where(
            _PATCH.namespace_id == _identity(namespace_id),
            _PATCH.next_check_at <= now,
        )
        .order_by(_PATCH.next_check_at, _PATCH.attempt_id)
        .limit(EXPIRY_BATCH)
        .with_for_update(skip_locked=True)
    )
    rows = (await connection.execute(query)).all()
    if not rows:
        return 0
    policies = await _policies(
        connection,
        namespace_id,
        {_identity(run_id) for _, run_id, owned in rows if owned},
    )
    schedule: dict[str, datetime | None] = {}
    expired: list[str] = []
    for attempt_id, run_id, owned in rows:
        identity = _identity(attempt_id)
        policy = policies.get(run_id) if owned else None
        if policy is None:
            schedule[identity] = now + RECHECK
        elif policy.result_expired(now):
            expired.append(identity)
            schedule[identity] = None
        else:
            schedule[identity] = _deadline(policy)
    await connection.execute(
        update(attempt_patch)
        .where(_PATCH.attempt_id == bindparam("identity"))
        .values(next_check_at=bindparam("deadline")),
        [
            {"identity": identity, "deadline": deadline}
            for identity, deadline in schedule.items()
        ],
    )
    if not expired:
        return 0
    removed = await connection.execute(
        delete(attempt_patch_payload)
        .where(_DATA.attempt_id.in_(expired))
        .returning(_DATA.attempt_id)
    )
    return len(removed.all())
