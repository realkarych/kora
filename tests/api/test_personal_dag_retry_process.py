from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.cel_eval.thread import Evaluator
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture, captured
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_dispatcher
from kora.observability import LoggingSettings
from tests.api.claim_support import BEARER, application, request
from tests.api.deployment_cases import evaluator
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import SINGLE_RETRY, Workflow
from tests.engine.test_retry_dispatchers import change_first_pid, queued_retry
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "evaluator", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_restart_rejects_changed_process_before_retry_dispatch(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir, api_capture, preparer, {"b": [{}, {"text": "unreachable"}]}
    )
    async with flow.serve(SINGLE_RETRY, stop_after="b") as (_, database):
        await flow.until("b")
        async with database.transaction() as writer:
            await change_first_pid(writer)
            queued = (
                await writer.execute(select(attempt.c.id).where(attempt.c.number == 2))
            ).scalar_one()
    flow.turns.clear()
    flow.claims.clear()

    async with flow.serve(until_polled=queued) as (_, database):
        async with database.read_transaction() as reader:
            granted = await reader.scalar(
                select(attempt_dispatcher.c.id).where(
                    attempt_dispatcher.c.attempt_id == queued
                )
            )

    assert granted is None
    assert not flow.turns
    assert not flow.claims


@pytest.mark.asyncio
async def test_retry_result_rejects_changed_process(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(storage_dir, api_capture, preparer, {"b": [{}, {"text": "ok"}]})
    async with flow.serve(SINGLE_RETRY) as (client, database):
        await flow.finished(database)
        result = (await client.get_run_result("default", flow.run_id)).response
        async with database.transaction() as writer:
            await change_first_pid(writer)

        with pytest.raises(ApiError) as refused:
            await client.get_run_result("default", flow.run_id)

    assert result.output == {"text": "ok"}
    assert refused.value.status == 503


@pytest.mark.asyncio
async def test_retry_claim_receipt_rejects_changed_process(
    database: Database, evaluator: Evaluator
) -> None:
    retry = await queued_retry(database, evaluator)
    clock = AuthorityClock(retry.clock.now())
    with captured("api", LoggingSettings(), "retry-replay", clock.now) as capture:
        app = await application(database, capture, clock, retry)
        worker = retry.query.worker_id
        body = request(retry)
        async with KoraClient("http://127.0.0.1", BEARER, asgi_app=app) as client:
            granted = await client.claim_worker(worker, body)
            replayed = await client.claim_worker(worker, body)
            async with database.transaction() as writer:
                await change_first_pid(writer)

            with pytest.raises(ApiError) as refused:
                await client.claim_worker(worker, body)

    assert granted.claim is not None
    assert granted.claim.attempt_id == retry.binding.attempt_id
    assert replayed == granted
    assert refused.value.status == 503
