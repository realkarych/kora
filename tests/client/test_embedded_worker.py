import asyncio

import pytest
from anyio import CancelScope
from starlette.types import Receive, Scope, Send

from kora.api.exchange import ApiExchange, current_exchange
from kora.client import ClientError
from kora.client.errors import Failure, Outcome
from kora.db.connection import Database
from kora.standalone._embedded_worker import EmbeddedWorkerBinding
from tests.api.claim_support import BEARER, claim_api, request
from tests.api.deployment_cases import evaluator
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import ClaimCase, state
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["claim_api", "evaluator"]


@pytest.mark.asyncio
async def test_only_the_original_task_can_use_the_embedded_client(
    database: Database, claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange]
) -> None:
    case, _, app = claim_api
    query = case.query
    task = asyncio.current_task()
    assert task is not None
    binding = EmbeddedWorkerBinding(
        task, case.principal, query.incarnation_id, query.execution_domain_id
    )
    client = binding.client(app, BEARER)
    before = await state(database)
    try:
        with pytest.raises(RuntimeError, match="binding is unavailable"):
            binding.client(app, BEARER)
        with pytest.raises(ClientError) as copied:
            await asyncio.create_task(
                client.claim_worker(query.worker_id, request(case))
            )
        assert copied.value.reason is Failure.DESTINATION_POLICY
        assert copied.value.outcome is Outcome.NOT_SENT
        with pytest.raises(ClientError) as wrong_route:
            await client.openapi()
        assert wrong_route.value.outcome is Outcome.NOT_SENT
        binding.stop()
        with pytest.raises(ClientError) as stopped:
            await client.claim_worker(query.worker_id, request(case))
        assert stopped.value.outcome is Outcome.NOT_SENT
        assert before == await state(database)
    finally:
        await binding.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["cancel", "timeout", "shutdown"])
async def test_embedded_claim_drains_original_exchange_before_releasing_slot(
    database: Database,
    claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange],
    interrupt: str,
) -> None:
    case, _, app = claim_api
    query = case.query
    ledger = ConnectionLedger(database)
    before = await state(database)
    start = asyncio.Event()
    entered = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    children: list[asyncio.Task[object]] = []

    async def hold(scope: Scope, receive: Receive, send: Send) -> None:
        child = asyncio.current_task()
        assert child is not None
        children.append(child)
        proof = current_exchange().embedded_claim
        assert proof is not None
        assert proof.live()
        entered.set()
        try:
            await release.wait()
            await app.application(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                draining.set()
                await release.wait()
                assert not proof.live()
                closed.set()

    async def run() -> None:
        await start.wait()
        await client.claim_worker(query.worker_id, request(case))

    worker = asyncio.create_task(run())
    binding = EmbeddedWorkerBinding(
        worker, case.principal, query.incarnation_id, query.execution_domain_id
    )
    client = binding.client(
        ApiExchange(hold, app.diagnostics, app.request_id),
        BEARER,
        request_timeout=1.0 if interrupt == "timeout" else 30.0,
    )
    shutdown: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(15):
            start.set()
            await entered.wait()
            if interrupt == "shutdown":
                binding.stop()
                shutdown = asyncio.create_task(binding.aclose())
            elif interrupt == "cancel":
                worker.cancel()
            await draining.wait()
            (child,) = children
            assert not child.done()
            assert not closed.is_set()
            assert not worker.done()
            if shutdown is not None:
                assert not shutdown.done()
            else:
                with pytest.raises(ClientError) as busy:
                    await client.claim_worker(query.worker_id, request(case))
                assert busy.value.reason is Failure.POOL
                assert busy.value.outcome is Outcome.NOT_SENT
            release.set()
            if interrupt == "timeout":
                with pytest.raises(ClientError) as expired:
                    await worker
                assert expired.value.reason is Failure.DEADLINE
                assert expired.value.outcome is Outcome.UNKNOWN
            else:
                with pytest.raises(asyncio.CancelledError):
                    await worker
            if shutdown is not None:
                await shutdown
            assert child.done()
            assert closed.is_set()
            assert ledger.outstanding == database.units_in_flight() == 0
            assert before == await state(database)
            with pytest.raises(RuntimeError, match="binding is unavailable"):
                binding.client(app, BEARER)
    finally:
        release.set()
        binding.stop()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await binding.aclose()
        if shutdown is not None:
            await shutdown
