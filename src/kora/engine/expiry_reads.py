import re
from datetime import datetime

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import attempt, run, run_promotion_admission
from kora.db.types import SQLITE
from kora.engine.deadline_records import duration_us
from kora.engine.expiry_context import ExpiryContext, bounded_json
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.run_promotion_read import (
    SQLITE_RUN_RECORD_WIDTH,
    ManualPromotionHeader,
    PromotionReadLimits,
    promotion_receipt_match,
    sqlite_record_width,
)
from kora.ir.scalars import Duration
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity_records import Identifier

_SQLITE_ATTEMPT_WIDTH = sqlite_record_width(list(attempt.c))

UNITS: dict[str, int] = {
    "ms": 1000,
    "s": 1_000_000,
    "m": 60_000_000,
    "h": 3_600_000_000,
    "d": 86_400_000_000,
}


async def admit_attempt_read(context: ExpiryContext, attempt_id: str) -> bool:
    if context.connection.dialect.name != SQLITE:
        return True
    return (
        await context.connection.scalar(
            select(_SQLITE_ATTEMPT_WIDTH <= context.attempt_bytes).where(
                attempt.c.id == attempt_id
            )
        )
        is True
    )


def timeout_reached(start: datetime, now: datetime, timeout: str | None) -> bool:
    if timeout is None or now < start:
        return False
    match = re.fullmatch(r"([0-9]+)(ms|s|m|h|d)", timeout)
    if match is None:
        raise ValueError("the run timeout is invalid")
    digits, unit = match.groups()
    digits = digits.lstrip("0") or "0"
    elapsed = str(duration_us(now - start) // UNITS[unit])
    return len(digits) < len(elapsed) or (
        len(digits) == len(elapsed) and digits <= elapsed
    )


class RunLimits(BoundaryModel):
    timeout: Duration | None = None


class ExpiryRun(BoundaryModel):
    status: str
    started_at: datetime | None
    deadline_expired_at: datetime | None
    rerun_of_run_id: Identifier | None
    trigger: ManualPromotionHeader
    limits: RunLimits

    def due_at(self, now: datetime) -> bool:
        return (
            self.status == "running"
            and self.started_at is not None
            and (
                self.deadline_expired_at is not None
                or timeout_reached(self.started_at, now, self.limits.timeout)
            )
        )


async def read_expiry_run(context: ExpiryContext) -> ExpiryRun | None:
    return await read_expiry_run_source(
        context.connection, context.scope, context.run_id, context.limits
    )


async def read_expiry_run_source(
    connection: AsyncConnection,
    scope: GraphResourceScope,
    run_id: str,
    limits: PromotionReadLimits,
) -> ExpiryRun | None:
    fields = run_promotion_admission.c
    admission = select(fields.run_id, fields.receipt_id).where(
        promotion_receipt_match(scope, run_id, limits)
    )
    matches = and_(
        run.c.namespace_id == scope.namespace_id,
        run.c.graph_id == scope.graph_id,
        run.c.graph_version_id == scope.version_id,
    )
    if connection.dialect.name == SQLITE:
        admission = admission.where(func.typeof(fields.receipt_id) == "text")
        fits = SQLITE_RUN_RECORD_WIDTH <= limits.parent_bytes
        matches = case((fits, matches), else_=False)
    admitted = admission.cte().prefix_with("MATERIALIZED")
    statement = (
        select(
            admitted.c.receipt_id,
            run.c.status,
            run.c.started_at,
            run.c.deadline_expired_at,
            run.c.rerun_of_run_id,
            bounded_json(run.c.trigger, limits.parent_bytes).label("trigger"),
            bounded_json(run.c.limits, limits.parent_bytes).label("limits"),
        )
        .select_from(admitted.join(run, run.c.id == admitted.c.run_id))
        .where(matches)
    )
    with await connection.execute(statement) as result:
        row = result.mappings().one_or_none()
    if row is None:
        return None
    values = dict(row)
    receipt = values.pop("receipt_id")
    try:
        saved = ExpiryRun.model_validate(values)
    except ValueError:
        return None
    return saved if saved.trigger.occurrence_key == receipt else None
