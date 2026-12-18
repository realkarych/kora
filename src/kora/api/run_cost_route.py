import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from starlette.requests import Request
from starlette.responses import Response

from kora.api.exchange import COMPONENT
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    refusal,
)
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.maintenance import NativeReadUnavailable
from kora.db.run_cost import RunCostLimit, SavedAttemptCost, read_attempt_costs
from kora.engine.approval_cost_totals import (
    TOKEN_FIELDS,
    ApprovalCostOverflow,
    ApprovalCostTotals,
)
from kora.engine.authorization import NamespaceOperation
from kora.ir.cost import RunCost, TokenField
from kora.models.errors import ApiErrorCode, ReadProjectionDetails
from kora.models.run_cost import (
    COST_BYTES,
    AttemptCost,
    NodeCost,
    RunCostTree,
    TokenTotals,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.time import Clock

FINISHED = CATALOG.register(
    EventSpec(
        "api.run_cost.finished",
        COMPONENT,
        Level.DEBUG,
        "saved run cost read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


def token_totals(cost: RunCost) -> TokenTotals:
    unknown: set[TokenField] = {
        name for model in cost.models for name in model.unknown_token_fields
    }
    if (
        cost.missing_report_attempts
        or cost.attribution_gap_attempts
        or cost.observation_gap_attempts
    ):
        unknown.update(TOKEN_FIELDS)
    return TokenTotals(
        input_tokens=sum(model.input_tokens for model in cost.models),
        cached_input_tokens=sum(model.cached_input_tokens for model in cost.models),
        cache_creation_tokens=sum(model.cache_creation_tokens for model in cost.models),
        output_tokens=sum(model.output_tokens for model in cost.models),
        reasoning_tokens=sum(model.reasoning_tokens for model in cost.models),
        unknown_token_fields=tuple(sorted(unknown)),
    )


def cost_tree(
    run: str, at: datetime, attempts: tuple[SavedAttemptCost, ...]
) -> RunCostTree:
    total = ApprovalCostTotals(at)
    groups: dict[str, list[SavedAttemptCost]] = {}
    for saved in attempts:
        path = re.sub(r"\[[0-9]+\]", "", saved.path)
        groups.setdefault(path, []).append(saved)
    nodes: list[NodeCost] = []
    for path, group in sorted(groups.items()):
        node = ApprovalCostTotals(at)
        details: list[AttemptCost] = []
        for saved in group:
            attempt = ApprovalCostTotals(at)
            for ledger in (total, node, attempt):
                ledger.add_attempt(saved.attempt)
                for usage in saved.models.values():
                    ledger.add_usage(usage)
            details.append(
                AttemptCost.model_validate(
                    {
                        "node_instance_id": "node_" + saved.node_id,
                        "node_path": saved.path,
                        "attempt_id": "att_" + saved.attempt_id,
                        "number": saved.number,
                        "status": saved.attempt.status,
                        "cancel_cause": saved.cancel_cause,
                        "unsettled": saved.attempt.unsettled,
                        "cost": attempt.value(),
                    }
                )
            )
        nodes.append(
            NodeCost(node_path=path, cost=node.value(), attempts=tuple(details))
        )
    cost = total.value()
    return RunCostTree(
        run_id=run, cost=cost, token_totals=token_totals(cost), nodes=tuple(nodes)
    )


@dataclass(frozen=True, slots=True)
class RunCostRoute:
    database: Database
    clock: Clock

    async def __call__(self, ns: str, run: str, request: Request) -> Response:
        return await bounded_run_read(
            request, FINISHED, partial(self.read, ns, run, request)
        )

    async def read(
        self,
        ns: str,
        run: str,
        request: Request,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        try:
            async with self.database.read_snapshot(deadline=deadline) as connection:
                target = await authorized_run(
                    connection, ns, run, NamespaceOperation.READ
                )
                if isinstance(target, Response):
                    return target, 0
                scoped.set()
                if request.scope.get("query_string") or (
                    body.done() and not body.result()
                ):
                    return refusal(ApiErrorCode.VALIDATION), 0
                at = self.clock.now()
                attempts = await read_attempt_costs(connection, *target)
            content = cost_tree(run, at, attempts).model_dump_json().encode()
            if len(content) > COST_BYTES:
                raise RunCostLimit()
        except (RunCostLimit, ApprovalCostOverflow):
            details = ReadProjectionDetails(
                reason="read_projection_too_large", run_id=run
            )
            return refusal(ApiErrorCode.CONFLICT, details), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except NativeReadUnavailable:
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        except (ValueError, ArithmeticError):
            return refusal(ApiErrorCode.INTERNAL), 0
        return Response(
            content,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        ), len(attempts)
