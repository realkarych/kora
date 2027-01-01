from datetime import datetime

from sqlalchemy import Text, case, column, func, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import Select

from kora.db.claim_source_values import ClaimSourcesRejected, ClaimWriterFailed
from kora.db.identifiers import is_identifier
from kora.db.tables import attempt, worker
from kora.db.transactions import writer_transaction
from kora.db.types import SQLITE
from kora.db.worker_claim_poll_v1 import CANDIDATE_PREDICATE

MAX_CANDIDATES: int = 32
_RUNTIME = column("runtime", Text())
_IDENTITY = column("id", Text())


def _candidate_query(
    connection: AsyncConnection, runtime: str, after: str | None, ceiling: str | None
) -> Select[str]:
    source = (
        text("main.attempt INDEXED BY ix_attempt_claim_candidate")
        if connection.dialect.name == SQLITE
        else attempt
    )
    statement = (
        select(case((func.octet_length(_IDENTITY) <= 104, _IDENTITY), else_=""))
        .select_from(source)
        .where(CANDIDATE_PREDICATE)
    )
    if connection.dialect.name == SQLITE:
        statement = statement.where(_RUNTIME == runtime)
        if after is not None:
            statement = statement.where(_IDENTITY > after)
        if ceiling is not None:
            statement = statement.where(_IDENTITY <= ceiling)
    else:
        statement = statement.where(_RUNTIME >= runtime, _RUNTIME <= runtime)
        key = tuple_(_RUNTIME, _IDENTITY)
        if after is not None:
            statement = statement.where(key > (runtime, after))
        if ceiling is not None:
            statement = statement.where(key <= (runtime, ceiling))
    return statement


async def claim_sweep_ceiling(
    connection: AsyncConnection, runtime: str, page_end: str
) -> str:
    statement = _candidate_query(connection, runtime, page_end, None)
    highest = await connection.scalar(
        statement.order_by(_RUNTIME.desc(), _IDENTITY.desc()).limit(1)
    )
    if highest is None:
        return page_end
    if type(highest) is not str or not is_identifier(highest):
        raise ClaimWriterFailed()
    return highest


async def claim_candidates(
    connection: AsyncConnection,
    runtime: str,
    after: str | None,
    ceiling: str | None = None,
) -> tuple[str, ...]:
    rows = await connection.scalars(
        _candidate_query(connection, runtime, after, ceiling)
        .order_by(_RUNTIME, _IDENTITY)
        .limit(MAX_CANDIDATES)
    )
    result = tuple(rows)
    if any(type(value) is not str or not is_identifier(value) for value in result):
        raise ClaimSourcesRejected()
    return tuple(str(value) for value in result)


async def claim_sweep_page(
    connection: AsyncConnection, runtime: str, after: str | None, ceiling: str | None
) -> tuple[tuple[str, ...], str | None]:
    if ceiling is not None and after is not None and after > ceiling:
        ceiling = None
    if ceiling is not None:
        if after is None or after < ceiling:
            page = await claim_candidates(connection, runtime, after, ceiling)
            if page:
                return page, ceiling
        remaining = _candidate_query(connection, runtime, None, ceiling)
        if await connection.scalar(select(remaining.exists())):
            return (), None
    page = await claim_candidates(connection, runtime, after)
    return page, page[-1] if 0 < len(page) < MAX_CANDIDATES else None


async def advance_claim_cursor(
    connection: AsyncConnection,
    worker_id: str,
    previous: str | None,
    generation: int,
    position: str | None,
    now: datetime,
) -> bool:
    writer_transaction(connection).require_active()
    if type(generation) is not int or not 0 <= generation < 2**63 - 1:
        raise ClaimSourcesRejected()
    result = await connection.execute(
        update(worker)
        .where(
            worker.c.id == worker_id,
            worker.c.claim_cursor.is_(None)
            if previous is None
            else worker.c.claim_cursor == previous,
            worker.c.claim_cursor_generation == generation,
        )
        .values(
            claim_cursor=position,
            claim_cursor_generation=generation + 1,
            updated_at=now,
        )
    )
    return result.rowcount == 1
