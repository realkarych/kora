import re
from dataclasses import dataclass, field

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import is_identifier
from kora.db.judge_preferences_v1 import DOCUMENT_BYTES
from kora.db.tables import judge_preference
from kora.db.transactions import writer_transaction
from kora.db.types import POSTGRESQL, SQLITE


@dataclass(frozen=True)
class StoredPreference:
    revision: str
    document: str = field(repr=False)


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid judge preference digest")
    return value


def _document(value: object) -> bytes:
    if (
        not isinstance(value, bytes)
        or not 1 <= len(value) <= DOCUMENT_BYTES
        or b"\x00" in value
    ):
        raise ValueError("invalid judge preference document")
    return value


def _key(version_id: str, actor_digest: str) -> dict[str, str]:
    if not is_identifier(version_id):
        raise ValueError("invalid judge preference version")
    return {"graph_version_id": version_id, "actor_digest": _digest(actor_digest)}


async def read_preference(
    connection: AsyncConnection, version_id: str, actor_digest: str
) -> StoredPreference | None:
    c = judge_preference.c
    query = (
        select(
            case((func.octet_length(c.revision) <= 128, c.revision)),
            case((func.octet_length(c.document) <= DOCUMENT_BYTES, c.document)),
        )
        .select_from(judge_preference)
        .filter_by(**_key(version_id, actor_digest))
        .limit(2)
    )
    row = (await connection.execute(query)).one_or_none()
    if row is None:
        return None
    try:
        return StoredPreference(_digest(row[0]), _document(row[1]).decode())
    except UnicodeDecodeError:
        raise ValueError("invalid judge preference encoding") from None


async def save_preference(
    connection: AsyncConnection,
    version_id: str,
    actor_digest: str,
    expected: str | None,
    value: StoredPreference,
) -> bool:
    writer_transaction(connection).require_active()
    key = _key(version_id, actor_digest)
    revision = _digest(value.revision)
    if len(value.document) > DOCUMENT_BYTES:
        raise ValueError("invalid judge preference document")
    try:
        document = _document(value.document.encode())
    except UnicodeEncodeError:
        raise ValueError("invalid judge preference encoding") from None
    if expected is None:
        if connection.dialect.name == POSTGRESQL:
            create = postgres_insert(judge_preference)
        elif connection.dialect.name == SQLITE:
            create = sqlite_insert(judge_preference)
        else:
            raise RuntimeError("unsupported judge preference backend")
        statement = create.values(
            **key, revision=revision, document=document
        ).on_conflict_do_nothing(index_elements=["graph_version_id", "actor_digest"])
    else:
        statement = (
            update(judge_preference)
            .filter_by(**key, revision=_digest(expected))
            .values(revision=revision, document=document)
        )
    result = await connection.execute(statement.returning(literal(1)))
    return result.one_or_none() is not None
