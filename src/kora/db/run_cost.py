from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.approval_cost_reads import (
    CostAttempt,
    CostUsage,
    cost_attempt_value,
    cost_usage_value,
    lifecycle_projection,
)
from kora.db.cost_reads import (
    COVERAGE_BYTE_LIMIT,
    CostReadRefused,
    admit_projection,
    payload_projection,
    required_text,
    scalar_projection,
    usage_projection,
)
from kora.db.run_scope_usage import usage_rows
from kora.db.tables import attempt, node_instance, run, usage_record
from kora.db.types import PATH_LENGTH

MAX_COST_ROWS = 2048


class RunCostLimit(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SavedAttemptCost:
    path: str
    node_id: str
    attempt_id: str
    number: int
    cancel_cause: str | None
    attempt: CostAttempt
    models: dict[str, CostUsage] = field(default_factory=dict[str, CostUsage])


async def read_attempt_costs(
    connection: AsyncConnection, namespace_id: str, run_id: str
) -> tuple[SavedAttemptCost, ...]:
    statement = (
        select(
            *scalar_projection(connection, node_instance.c.node_path, PATH_LENGTH * 2),
            *scalar_projection(connection, node_instance.c.kind),
            *scalar_projection(connection, attempt.c.node_instance_id),
            *scalar_projection(connection, attempt.c.id.label("physical_id")),
            *scalar_projection(connection, attempt.c.number),
            *scalar_projection(connection, attempt.c.cancel_cause),
            *lifecycle_projection(connection),
            *payload_projection(connection, attempt.c.started_at, 128),
            *scalar_projection(connection, attempt.c.lease_epoch),
            attempt.c.execution_domain_id.is_not(None).label("domain_recorded"),
            attempt.c.worker_id.is_not(None).label("worker_recorded"),
            usage_record.c.id.is_not(None).label("has_usage"),
            *payload_projection(
                connection, attempt.c.usage_coverage, COVERAGE_BYTE_LIMIT
            ),
            *usage_projection(connection),
        )
        .select_from(
            run.join(node_instance)
            .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
            .outerjoin(usage_record, usage_record.c.attempt_id == attempt.c.id)
        )
        .where(run.c.namespace_id == namespace_id, run.c.id == run_id)
        .limit(MAX_COST_ROWS + 1)
    )
    attempts: dict[str, SavedAttemptCost] = {}
    count = 0
    async with usage_rows(connection, statement, {}) as result:
        async for row in result.mappings():
            count += 1
            if count > MAX_COST_ROWS:
                raise RunCostLimit()
            admit_projection(row)
            key = required_text(row["physical_id"])
            if key not in attempts:
                number: object = row["number"]
                if type(number) is not int or number < 1:
                    raise CostReadRefused()
                attempts[key] = SavedAttemptCost(
                    required_text(row["node_path"]),
                    required_text(row["node_instance_id"]),
                    key,
                    number,
                    row["cancel_cause"],
                    cost_attempt_value(row),
                )
            if row["has_usage"]:
                saved = cost_usage_value(row)
                models = attempts[key].models
                if saved.usage.model in models or len(models) >= 64:
                    raise CostReadRefused()
                models[saved.usage.model] = saved
    return tuple(sorted(attempts.values(), key=lambda item: (item.path, item.number)))
