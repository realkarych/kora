import asyncio
import json
from collections.abc import AsyncGenerator

import pytest
from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled

from kora.api.exchange import ApiExchange
from kora.api.request_upload_body import RequestUploadBody
from kora.cel_eval.thread import Evaluator
from kora.client import ClientError
from kora.client.errors import Failure, Outcome
from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.observability import Level, LoggingSettings
from kora.protocols.storage_models import MAX_CHUNK_BYTES
from kora.standalone._embedded_worker import EmbeddedWorkerBinding
from tests.api.claim_support import BEARER, application, request
from tests.api.deployment_cases import evaluator
from tests.api.test_embedded_request_transfer import (
    TransferObservation,
    TransferSource,
    transfer_for,
)
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import ClaimCase, claim_case, state
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["evaluator"]


class HeldSource(TransferSource):
    def __init__(self, value: bytes, hold_read: bool) -> None:
        super().__init__(value)
        self.hold_read = hold_read
        self.started = asyncio.Event()
        self.reading = False
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def read(self, maximum: int) -> bytes:
        self.reading = True
        self.started.set()
        if self.hold_read:
            await self.release.wait()
        return await super().read(maximum)

    async def aclose(self) -> None:
        self.closing.set()
        self.started.set()
        await self.release.wait()
        await super().aclose()
        self.closed.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt", ["cancel", "repeat", "timeout", "shutdown", "close"]
)
async def test_bound_transfer_retains_slot_until_source_retires(
    database: Database,
    evaluator: Evaluator,
    interrupt: str,
) -> None:
    case = await claim_case(database, evaluator)
    clock = AuthorityClock()
    with captured(
        "api", LoggingSettings(level=Level.DEBUG), "interrupt", clock.now
    ) as capture:
        app = await application(database, capture, clock, case)
        await interrupt_transfer(database, case, clock, app, interrupt)
    logs = capture.finish()
    expected = [("DEBUG", "ok")]
    if interrupt != "shutdown":
        expected.append(("WARNING", "client_error"))
    expected.append(
        ("WARNING", "client_error")
        if interrupt == "timeout"
        else ("DEBUG", "cancelled")
    )
    assert [
        (r["level"], r["outcome"])
        for r in logs
        if r["event"] == "client.request.completed"
    ] == expected
    assert BEARER not in json.dumps(logs)
    assert "private-transfer-" not in json.dumps(logs)


async def interrupt_transfer(
    database: Database,
    case: ClaimCase,
    clock: AuthorityClock,
    app: ApiExchange,
    interrupt: str,
) -> None:
    ledger = ConnectionLedger(database)
    observation = TransferObservation(database, app, clock)
    source = HeldSource(b"", interrupt != "close")
    start = asyncio.Event()
    entered = asyncio.Event()
    committed = asyncio.Event()
    snapshot: list[dict[str, list[dict[str, object]]]] = []

    async def run() -> None:
        await start.wait()
        response = await client.claim_worker(case.query.worker_id, request(case))
        assert response.claim is not None
        transfer = transfer_for(response.claim, case.identifiers.new())
        source.value = transfer.payload
        entered.set()
        await committed.wait()
        deadline = (
            asyncio.get_running_loop().time() + 3 if interrupt == "timeout" else None
        )
        await client.transfer_request(
            transfer.attempt, transfer.data, source, deadline=deadline
        )

    worker = asyncio.create_task(run())
    worker.add_done_callback(lambda _: entered.set())
    worker.add_done_callback(lambda _: source.started.set())
    binding = EmbeddedWorkerBinding(
        worker,
        case.principal,
        case.query.incarnation_id,
        case.query.execution_domain_id,
    )
    client = binding.client(
        observation.app,
        BEARER,
        diagnostics=app.diagnostics,
        request_timeout=30,
    )
    shutdown: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(30):
            start.set()
            await entered.wait()
            if worker.done():
                await worker
                pytest.fail("The Worker exited before starting the transfer")
            snapshot.append(await state(database))
            committed.set()
            await source.started.wait()
            if not source.reading:
                source.release.set()
                await worker
                pytest.fail("The Worker exited without reading the transfer")
            if interrupt in {"cancel", "repeat"}:
                worker.cancel()
            elif interrupt == "shutdown":
                binding.stop()
                shutdown = asyncio.create_task(binding.aclose())
            await source.closing.wait()
            if interrupt in {"close", "repeat"}:
                worker.cancel()
            assert not worker.done()
            assert not source.closed.is_set()
            assert observation.closed == 1
            if shutdown is not None:
                assert not shutdown.done()
            else:
                with pytest.raises(ClientError) as busy:
                    await client.claim_worker(case.query.worker_id, request(case))
                assert busy.value.reason is Failure.POOL
                assert busy.value.outcome is Outcome.NOT_SENT
            source.release.set()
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
    finally:
        source.release.set()
        binding.stop()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await binding.aclose()
        if shutdown is not None:
            await shutdown

    assert source.closed.is_set()
    assert source.closes == 1
    assert len(observation.completed) == (1 if interrupt == "close" else 0)
    assert not observation.exchanges[0].live()
    assert ledger.outstanding == database.units_in_flight() == 0
    assert snapshot == [await state(database)]


@pytest.mark.asyncio
async def test_multipart_reader_joins_its_original_source_on_close_cancellation() -> (
    None
):
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def stream() -> AsyncGenerator[bytes, None]:
        try:
            yield b"--fixed\r\n"
        finally:
            closing.set()
            await release.wait()
            closed.set()

    body = RequestUploadBody(
        "multipart/form-data; boundary=fixed", stream(), MAX_CHUNK_BYTES
    )
    await body.require(b"--fixed\r\n")
    finishing = asyncio.create_task(body.aclose())
    try:
        async with asyncio.timeout(10):
            await closing.wait()
            finishing.cancel()
            assert not finishing.done()
            assert not closed.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await finishing
    finally:
        release.set()
        await body.aclose()
        await asyncio.gather(finishing, return_exceptions=True)
    assert closed.is_set()


class UnreleasedSource(TransferSource):
    def __init__(self, value: bytes, cancel: bool) -> None:
        super().__init__(value)
        self.available = False
        self.cancel = cancel
        self.attempts = 0
        self.retrying = asyncio.Event()
        self.release = asyncio.Event()

    async def aclose(self) -> None:
        self.attempts += 1
        if not self.available:
            if self.cancel:
                raise asyncio.CancelledError
            raise OSError("private-transfer-close")
        self.retrying.set()
        await self.release.wait()
        await super().aclose()


async def cancel_scope_at_barrier(scope: CancelScope, task: asyncio.Task[None]) -> None:
    processed = asyncio.Event()
    scope.cancel()
    asyncio.get_running_loop().call_soon(processed.set)
    await processed.wait()
    assert not task.done()
    assert task.cancelling() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("granted", [True, False])
async def test_failed_release_blocks_the_binding_until_actual_shutdown(
    database: Database,
    evaluator: Evaluator,
    cancel: bool,
    granted: bool,
) -> None:
    case = await claim_case(database, evaluator)
    clock = AuthorityClock()
    task = asyncio.current_task()
    assert task is not None
    binding = EmbeddedWorkerBinding(
        task, case.principal, case.query.incarnation_id, case.query.execution_domain_id
    )
    source = UnreleasedSource(b"", cancel)
    with captured(
        "api", LoggingSettings(level=Level.DEBUG), "source", clock.now
    ) as capture:
        app = await application(database, capture, clock, case)
        observation = TransferObservation(database, app, clock)
        client = binding.client(
            observation.app, BEARER, diagnostics=capture.diagnostics
        )
        try:
            response = await client.claim_worker(case.query.worker_id, request(case))
            assert response.claim is not None
            before = await state(database)
            transfer = transfer_for(response.claim, case.identifiers.new())
            source.value = transfer.payload
            attempt = transfer.attempt if granted else "other"
            with pytest.raises(ClientError) as failed:
                await client.transfer_request(attempt, transfer.data, source)
            assert failed.value.reason is (
                Failure.STREAM if granted else Failure.DESTINATION_POLICY
            )
            assert failed.value.outcome is (
                Outcome.UNKNOWN if granted else Outcome.NOT_SENT
            )
            assert source.attempts == 1
            assert source.closes == 0
            assert bool(source.reads) == granted
            with pytest.raises(ClientError) as busy:
                await client.claim_worker(case.query.worker_id, request(case))
            assert busy.value.reason is Failure.POOL
            assert busy.value.outcome is Outcome.NOT_SENT
            with pytest.raises(ClientError) as retry:
                await client.transfer_request(transfer.attempt, transfer.recover, None)
            assert retry.value.reason is Failure.POOL
            with pytest.raises(ClientError) as overlap:
                await client.transfer_request(transfer.attempt, transfer.data, source)
            assert overlap.value.reason is Failure.POOL
            assert source.attempts == 1
            with pytest.raises(OSError, match="Worker source"):
                await binding.aclose()
            assert source.attempts == 2
            assert source.closes == 0
            source.available = True
            scope = CancelScope()

            async def close() -> None:
                with scope:
                    await binding.aclose()
                    raise AssertionError("shutdown cancellation was lost")

            shutdown = asyncio.create_task(close())
            try:
                async with asyncio.timeout(10):
                    await source.retrying.wait()
                    await cancel_scope_at_barrier(scope, shutdown)
                    assert source.closes == 0
                    source.release.set()
                    await shutdown
            finally:
                source.release.set()
                await asyncio.gather(shutdown, return_exceptions=True)
            assert scope.cancelled_caught
        finally:
            source.available = True
            source.release.set()
            await binding.aclose()
    assert source.attempts == 3
    assert source.closes == 1
    assert len(observation.completed) == int(granted)
    assert before == await state(database)
    logs = capture.finish()
    assert [
        (r["level"], r["outcome"], r.get("code"))
        for r in logs
        if r["event"] == "client.request.completed"
    ] == [
        ("DEBUG", "ok", None),
        ("WARNING", "client_error", "CLT004" if granted else "CLT001"),
        *[("WARNING", "client_error", "CLT001")] * 3,
    ]
    for sensitive in (
        BEARER,
        "private-transfer-",
        transfer.recover.upload_ref,
        transfer.data.digest,
    ):
        assert sensitive not in json.dumps(logs)


@pytest.mark.asyncio
async def test_reader_close_shields_the_wait_from_level_cancellation() -> None:
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    scope = CancelScope()

    async def stream() -> AsyncGenerator[bytes, None]:
        try:
            yield b"--fixed\r\n"
        finally:
            closing.set()
            await release.wait()
            closed.set()

    async def finish() -> None:
        with scope:
            await body.aclose()
            await checkpoint_if_cancelled()

    body = RequestUploadBody(
        "multipart/form-data; boundary=fixed", stream(), MAX_CHUNK_BYTES
    )
    await body.require(b"--fixed\r\n")
    finishing = asyncio.create_task(finish())
    try:
        async with asyncio.timeout(10):
            await closing.wait()
            await cancel_scope_at_barrier(scope, finishing)
            assert not closed.is_set()
            release.set()
            await finishing
    finally:
        release.set()
        await body.aclose()
        await asyncio.gather(finishing, return_exceptions=True)
    assert scope.cancelled_caught
    assert closed.is_set()
