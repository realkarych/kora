import re
from dataclasses import dataclass, field

from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import byte_size
from kora.db.identifiers import is_identifier
from kora.db.judge_preferences_v1 import DOCUMENT_BYTES
from kora.db.tables import judge_preference
from kora.db.transactions import writer_transaction
from kora.db.types import POSTGRESQL, SQLITE
from kora.ir.text import fits_utf8


@dataclass(frozen=True)
class StoredPreference:
    revision: str
    document: str = field(repr=False)


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid judge preference digest")
    return value


def _document(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= DOCUMENT_BYTES
        or "\x00" in value
        or not fits_utf8(value, DOCUMENT_BYTES)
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
            case((byte_size(connection, c.revision) <= 64, c.revision)),
            case((byte_size(connection, c.document) <= DOCUMENT_BYTES, c.document)),
        )
        .select_from(judge_preference)
        .filter_by(**_key(version_id, actor_digest))
        .limit(2)
    )
    row = (await connection.execute(query)).one_or_none()
    if row is None:
        return None
    return StoredPreference(_digest(row[0]), _document(row[1]))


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
    document = _document(value.document)
    if expected is None:
        if connection.dialect.name == POSTGRESQL:
            create = postgres_insert(judge_preference)
        elif connection.dialect.name == SQLITE:
            create = sqlite_insert(judge_preference)
        else:
            raise RuntimeError("unsupported judge preference backend")
        statement = (
            create.values(**key, revision=revision, document=document)
            .on_conflict_do_nothing(index_elements=["graph_version_id", "actor_digest"])
            .returning(judge_preference.c.revision)
        )
    else:
        statement = (
            update(judge_preference)
            .filter_by(**key, revision=_digest(expected))
            .values(revision=revision, document=document)
            .returning(judge_preference.c.revision)
        )
    return (await connection.execute(statement)).scalar_one_or_none() == revision
