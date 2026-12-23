from dataclasses import replace

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment import PreparedDeployment, prepare_graph_deployment
from kora.cel_eval.thread import Evaluator
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database
from kora.db.tables import (
    attempt,
    attempt_dispatcher,
    attempt_first_claim_basis,
    node_instance,
)
from kora.engine.agent_completion import finish_agent
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.claim_context import ClaimQuery
from kora.ir import ErrorClass
from kora.protocols.identity import MAX_PID, ProcessIdentity
from tests.api.claim_support import admit_expiry_run
from tests.api.deployment_cases import (
    DEFAULT_POLICY,
    SELECTION,
    SELECTORS,
    evaluator,
    skeleton_ir,
)
from tests.engine.claim_support import ClaimCase, claim_case_from_deployment
from tests.engine.graph_output_cases import child
from tests.engine.test_agent_completion import REQUEST, closed_grant
from tests.engine.test_claim_snapshot import LIMITS
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

__all__ = ["evaluator"]


async def change_first_pid(writer: AsyncConnection) -> None:
    grant = attempt_dispatcher.c
    row = (
        await writer.execute(
            select(grant.id, grant.process)
            .join(attempt, grant.attempt_id == attempt.c.id)
            .where(attempt.c.number == 1)
        )
    ).one()
    process = ProcessIdentity.model_validate(row.process)
    changed = {**process.model_dump(mode="json"), "pid": process.pid % MAX_PID + 1}
    await writer.execute(
        update(attempt_dispatcher).where(grant.id == row.id).values(process=changed)
    )


async def queued_retry(database: Database, evaluator: Evaluator) -> ClaimCase:
    ir = skeleton_ir(harness="codex")
    graph = child(ir, "graph")
    agent = child(graph, "nodes", "agent")
    graph["nodes"] = {"agent": agent}
    graph["params"] = {"type": "object"}
    graph["triggers"] = [{"kind": "manual"}]
    agent["retry"] = {"max_attempts": 2}
    agent["inputs"] = {"data": {"type": "StructuredOutput", "from": "$params"}}
    config = child(agent, "config")
    config["workspace"] = {"repo": "local"}
    config["output_schema"] = {"type": "object"}
    deployment = await prepare_graph_deployment(
        ir,
        SELECTORS,
        replace(SELECTION, harness="codex", personal=True),
        DEFAULT_POLICY,
        evaluator,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    )
    assert isinstance(deployment, PreparedDeployment)
    case = await claim_case_from_deployment(database, deployment)
    await admit_expiry_run(database, case, "1h")
    node = node_instance.c
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node.id == case.binding.node_id)
            .values(attempt_count=1)
        )
    decision = await case.claim(database)
    assert decision.delivery is not None
    snapshot = (await case.prepare(database)).snapshot
    async with closed_grant(database, case, decision.delivery.system) as (
        context,
        current,
    ):
        await finish_agent(
            context,
            current,
            request_digest=REQUEST,
            source_binding_digest=None,
            error=ErrorClass.ARTIFACT_INVALID,
            graph=(case.pin, LIMITS.graph),
            personal_sources=(snapshot.sources, LIMITS.sources),
        )
        queued = await context.connection.scalar(
            select(node.current_attempt_id).where(node.id == case.binding.node_id)
        )
    assert isinstance(queued, str)
    assert queued != case.binding.attempt_id
    return replace(
        case,
        binding=replace(case.binding, attempt_id=queued),
        query=ClaimQuery.model_validate(
            {**case.query.model_dump(), "claim_id": queued}
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["closed_at", "evidence", "missing", "malformed", "pid"]
)
async def test_retry_rechecks_dispatcher_after_prepare(
    database: Database, evaluator: Evaluator, field: str
) -> None:
    retry = await queued_retry(database, evaluator)
    prepared = await retry.prepare(database)
    grant = attempt_dispatcher.c
    async with database.transaction() as writer:
        prior = grant.attempt_id != retry.binding.attempt_id
        if field == "pid":
            await change_first_pid(writer)
        elif field == "missing":
            await writer.execute(
                delete(attempt_first_claim_basis).where(
                    attempt_first_claim_basis.c.dispatcher_id.in_(
                        select(grant.id).where(prior)
                    )
                )
            )
            await writer.execute(delete(attempt_dispatcher).where(prior))
        else:
            await writer.execute(
                update(attempt_dispatcher)
                .where(prior)
                .values({"evidence": {}} if field == "malformed" else {field: None})
            )

    async with database.transaction() as writer:
        result = await retry.apply(writer, prepared)
        dispatched = await writer.scalar(
            select(grant.id).where(grant.attempt_id == retry.binding.attempt_id)
        )

    assert result.outcome is ClaimOutcome.INELIGIBLE
    assert dispatched is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["closed_at", "evidence"])
async def test_retry_receipt_rechecks_closed_dispatcher(
    database: Database, evaluator: Evaluator, field: str
) -> None:
    retry = await queued_retry(database, evaluator)
    first = await retry.claim(database)
    replay = await retry.replay(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt_dispatcher)
            .where(attempt_dispatcher.c.attempt_id != retry.binding.attempt_id)
            .values({field: None})
        )

    with pytest.raises(ClaimSourcesRejected):
        await retry.replay(database)

    assert first.outcome is ClaimOutcome.GRANTED
    assert replay.outcome is ClaimOutcome.REPLAYED
