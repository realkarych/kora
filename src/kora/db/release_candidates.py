from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import release_candidate

_FIELDS = release_candidate.c
_METADATA = select(
    _FIELDS.id,
    _FIELDS.graph_id,
    _FIELDS.revision,
    _FIELDS.number,
    _FIELDS.author_id,
    _FIELDS.created_at,
    _FIELDS.content_digest,
    _FIELDS.ir_digest,
    _FIELDS.execution_contract_digest,
    _FIELDS.deployment_digest,
    _FIELDS.source_digest,
)


class CandidateStorageMismatch(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StoredCandidate:
    id: str
    graph_id: str
    revision: int
    number: int
    author_id: str
    created_at: datetime
    content_digest: str
    ir_digest: str
    execution_contract_digest: str
    deployment_digest: str
    source_digest: str | None


async def candidate_history(
    reader: AsyncConnection, graph_id: str, limit: int
) -> tuple[StoredCandidate, ...]:
    rows = await reader.execute(
        _METADATA.where(_FIELDS.graph_id == graph_id)
        .order_by(_FIELDS.number.desc())
        .limit(limit)
    )
    return tuple(StoredCandidate(*row) for row in rows)


async def candidate_by_content(
    reader: AsyncConnection, graph_id: str, content_digest: str, ir: str
) -> tuple[StoredCandidate, bool] | None:
    result = await reader.execute(
        _METADATA.add_columns((_FIELDS.ir == ir).label("matches")).where(
            _FIELDS.graph_id == graph_id, _FIELDS.content_digest == content_digest
        )
    )
    row = result.one_or_none()
    if row is None:
        return None
    return StoredCandidate(*row[:-1]), row.matches is True


async def insert_candidate(
    writer: AsyncConnection, record: StoredCandidate, ir: str
) -> None:
    await writer.execute(insert(release_candidate).values(**asdict(record), ir=ir))
    saved = await candidate_by_content(
        writer, record.graph_id, record.content_digest, ir
    )
    if saved != (record, True):
        raise CandidateStorageMismatch()
