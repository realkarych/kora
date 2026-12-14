import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import pytest
from starlette.requests import Request
from starlette.types import Message, Receive, Scope, Send

from kora.api.authentication import authenticate_route
from kora.api.exchange import ApiExchange, EmbeddedClaim, current_exchange
from kora.api.request_upload_body import (
    RequestUploadBody,
    RequestUploadBodyRejected,
    RequestUploadRecovery,
)
from kora.cel_eval.thread import Evaluator
from kora.client import ApiError, ClientError
from kora.client.errors import Failure, Outcome
from kora.client.request_uploads import RequestUploadStreamIncomplete
from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.models.request_uploads import (
    RequestUploadData,
    RequestUploadPart,
    RequestUploadRecover,
    RequestUploadRequest,
)
from kora.models.worker_claims import WorkerClaim
from kora.observability import Level, LoggingSettings
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import Principal
from kora.protocols.storage_models import MAX_CHUNK_BYTES
from kora.standalone._embedded_worker import EmbeddedWorkerBinding
from tests.api.claim_support import BEARER, application, claim_api, request
from tests.api.deployment_cases import evaluator
from tests.api.scheduler_claim_support import service_identity
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import ClaimCase, claim_case, state
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["claim_api", "evaluator"]


class TransferSource:
    def __init__(self, value: bytes) -> None:
        self.value = value
        self.position = 0
        self.reads: list[int] = []
        self.closes = 0

    async def read(self, maximum: int) -> bytes:
        self.reads.append(maximum)
        chunk = self.value[self.position : self.position + maximum]
        self.position += len(chunk)
        return chunk

    async def aclose(self) -> None:
        self.closes += 1


@dataclass(frozen=True)
class Transfer:
    attempt: str
    data: RequestUploadData
    recover: RequestUploadRecover
    payload: bytes


def transfer_for(claim: WorkerClaim, reference: str) -> Transfer:
    payload = json.dumps(
        {
            "version": 1,
            "run_id": claim.run_id,
            "attempt_id": claim.attempt_id,
            "config": {"prompt": "private-transfer-" + "雪" * 25000},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    data = RequestUploadData(
        mode="data",
        payload_kind="execution_request",
        lease_epoch=claim.lease_epoch,
        dispatcher_id=claim.dispatcher_id,
        digest=digest,
        size=len(payload),
        part=RequestUploadPart(
            index=0,
            final=True,
            upload_ref=reference,
            total_size=len(payload),
            payload_digest=digest,
        ),
    )
    recover = RequestUploadRecover(
        mode="recover",
        payload_kind="execution_request",
        lease_epoch=claim.lease_epoch,
        dispatcher_id=claim.dispatcher_id,
        upload_ref=reference,
        total_size=len(payload),
        payload_digest=digest,
    )
    return Transfer(claim.attempt_id, data, recover, payload)


class TransferObservation:
    def __init__(
        self, database: Database, app: ApiExchange, clock: AuthorityClock
    ) -> None:
        self.application = app
        self.authenticator = StaticTokenAuthenticator({}, database)
        self.clock = clock
        self.exchanges: list[EmbeddedClaim] = []
        self.completed: list[tuple[str, RequestUploadRequest, bytes]] = []
        self.refusals: list[str] = []
        self.closed = 0
        self.reused: list[bool] = []
        self.app = ApiExchange(self.dispatch, app.diagnostics, app.request_id)

    async def read(
        self, scope: Scope, receive: Receive, send: Send, proof: EmbeddedClaim
    ) -> None:
        request = Request(scope, receive)
        attempt = request.url.path.split("/")[-2]
        principal = await authenticate_route(
            request, self.authenticator, self.clock, "service", current_authority=True
        )
        if not isinstance(principal, Principal):
            self.refusals.append("authentication")
            return
        current_exchange().principal = principal
        self.exchanges.append(proof)
        async with RequestUploadBody(
            request.headers["content-type"], request.stream(), MAX_CHUNK_BYTES
        ) as body:
            part = await body.open()
            if not proof.authorize(principal, attempt, part.request):
                self.refusals.append("binding")
                return
            self.reused.append(proof.authorize(principal, attempt, part.request))
            if isinstance(part, RequestUploadRecovery):
                await part.require_complete()
                payload = b""
            else:
                async with part:
                    chunks = [chunk async for chunk in part]
                payload = b"".join(chunks)
            self.completed.append((attempt, part.request, payload))

    async def dispatch(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not scope["path"].endswith("/artifacts"):
            await self.application.application(scope, receive, send)
            return
        proof = current_exchange().embedded_claim
        if proof is None:
            self.refusals.append("unbound")
            return
        try:
            await self.read(scope, receive, send, proof)
        except RequestUploadBodyRejected:
            self.refusals.append("framing")
        except RequestUploadStreamIncomplete:
            self.refusals.append("source")
        finally:
            self.closed += 1


@pytest.mark.asyncio
async def test_original_task_transfers_once_then_sends_only_recovery_metadata(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    clock = AuthorityClock()
    worker = asyncio.current_task()
    assert worker is not None
    ledger = ConnectionLedger(database)
    binding = EmbeddedWorkerBinding(
        worker,
        case.principal,
        case.query.incarnation_id,
        case.query.execution_domain_id,
    )
    with captured(
        "api", LoggingSettings(level=Level.DEBUG), "transfer", clock.now
    ) as capture:
        app = await application(database, capture, clock, case)
        observation = TransferObservation(database, app, clock)
        client = binding.client(
            observation.app, BEARER, diagnostics=capture.diagnostics
        )
        try:
            grant = await client.claim_worker(case.query.worker_id, request(case))
            assert grant.claim is not None
            before = await state(database)
            transfer = transfer_for(grant.claim, case.identifiers.new())
            source = TransferSource(transfer.payload)

            with pytest.raises(ClientError) as lost:
                await client.transfer_request(transfer.attempt, transfer.data, source)
            reads = source.reads.copy()
            with pytest.raises(ClientError) as unknown:
                await client.transfer_request(transfer.attempt, transfer.recover, None)
        finally:
            await binding.aclose()

    assert grant.claim.run_id == case.binding.run.run_id
    assert transfer.attempt == case.binding.attempt_id
    assert lost.value.outcome is unknown.value.outcome is Outcome.UNKNOWN
    assert lost.value.reason is unknown.value.reason is Failure.STREAM
    assert observation.completed == [
        (transfer.attempt, transfer.data, transfer.payload),
        (transfer.attempt, transfer.recover, b""),
    ]
    first, second = observation.exchanges
    assert first is not second
    assert not first.live()
    assert not second.live()
    assert observation.reused == [False, False]
    assert not observation.refusals
    assert observation.closed == 2
    assert source.position == len(transfer.payload)
    assert (
        source.reads
        == reads
        == [MAX_CHUNK_BYTES, len(transfer.payload) - MAX_CHUNK_BYTES, 1]
    )
    assert source.closes == 1
    assert before == await state(database)
    assert ledger.outstanding == database.units_in_flight() == 0
    logs = capture.finish()
    assert [
        (r["level"], r["outcome"])
        for r in logs
        if r["event"] == "client.request.completed"
    ] == [("DEBUG", "ok"), ("WARNING", "client_error"), ("WARNING", "client_error")]
    for sensitive in (
        BEARER,
        "private-transfer-",
        transfer.recover.upload_ref,
        transfer.data.digest,
    ):
        assert sensitive not in json.dumps(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "task",
        "attempt",
        "epoch",
        "dispatcher",
        "other_target",
        "metadata",
        "principal",
        "missing",
        "nested",
        "stop",
        "digest",
        "truncated",
        "excess",
        "unverified",
    ],
)
async def test_transfer_refusal_leaves_the_original_grant_unchanged(
    database: Database,
    claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange],
    change: str,
) -> None:
    case, clock, app = claim_api
    task = asyncio.current_task()
    assert task is not None
    binding = EmbeddedWorkerBinding(
        task, case.principal, case.query.incarnation_id, case.query.execution_domain_id
    )
    observation = TransferObservation(database, app, clock)
    if change == "principal":
        await service_identity(
            database, case.binding.run.namespace_id, credential="another-worker"
        )

    async def intercept(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["path"].endswith("/artifacts"):
            if change == "stop":
                binding.stop()
            if change == "other_target":
                scope["path"] = "/api/v1/attempts/other/artifacts"
            if change == "nested":
                proof = current_exchange().embedded_claim
                assert proof is not None
                await observation.app.http_exchange(scope, receive, send, proof)
                return
            if change == "principal":
                scope["headers"] = [
                    (
                        k,
                        b"Bearer another-worker"
                        if k.lower() == b"authorization"
                        else v,
                    )
                    for k, v in scope["headers"]
                ]
            if change == "missing":
                scope["headers"] = [
                    (k, v) for k, v in scope["headers"] if k.lower() != b"authorization"
                ]
            if change == "unverified":
                await receive()
                await receive()
                return

        async def changed() -> Message:
            message = await receive()
            if change == "metadata" and scope["path"].endswith("/artifacts"):
                message["body"] = message["body"].replace(b'"index":0', b'"index":1')
            return message

        await observation.dispatch(scope, changed, send)

    client = binding.client(
        ApiExchange(intercept, app.diagnostics, app.request_id), BEARER
    )
    try:
        response = await client.claim_worker(case.query.worker_id, request(case))
        assert response.claim is not None
        before = await state(database)
        transfer = transfer_for(response.claim, case.identifiers.new())
        target = "other" if change == "attempt" else transfer.attempt
        data = transfer.data
        if change == "dispatcher":
            data = data.model_copy(update={"dispatcher_id": "other"})
        if change == "epoch":
            data = data.model_copy(update={"lease_epoch": data.lease_epoch + 1})
        payload = transfer.payload
        if change == "digest":
            payload = b"!" + payload[1:]
        elif change == "truncated":
            payload = payload[:-1]
        elif change == "excess":
            payload += b"!"
        source = TransferSource(payload)

        call = client.transfer_request(target, data, source)
        with pytest.raises(ClientError) as failure:
            await (asyncio.create_task(call) if change == "task" else call)
    finally:
        await binding.aclose()

    assert not observation.completed
    assert source.closes == 1
    if change in {"task", "attempt", "dispatcher", "epoch"}:
        assert failure.value.outcome is Outcome.NOT_SENT
        assert observation.closed == 0
    else:
        assert failure.value.outcome is Outcome.UNKNOWN
        if change != "unverified":
            assert observation.closed == 1
    if change in {"other_target", "metadata", "stop", "nested", "principal"}:
        assert observation.refusals == ["binding"]
    elif change == "missing":
        assert observation.refusals == ["authentication"]
    elif change == "digest":
        assert observation.refusals == ["framing"]
    elif change in {"truncated", "excess"}:
        assert observation.refusals == ["source"]
    if change not in {"digest", "truncated", "excess"}:
        assert not source.reads
    assert before == await state(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["extra", "oversized", "broken", "truncated", "digest", "part"]
)
async def test_request_reader_refuses_invalid_multipart_boundaries(fault: str) -> None:
    data = b"split"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    request_data = RequestUploadData(
        mode="data",
        dispatcher_id="original",
        lease_epoch=1,
        payload_kind="execution_request",
        size=len(data),
        digest=digest,
        part=RequestUploadPart(
            upload_ref="part",
            index=0,
            final=True,
            total_size=len(data),
            payload_digest=digest,
        ),
    )
    marker = b"\r\n--boundary"
    value = (
        b'--boundary\r\nContent-Disposition: form-data; name="meta"\r\n\r\n'
        + request_data.model_dump_json().encode()
        + marker
        + b'\r\nContent-Disposition: form-data; name="payload"\r\n\r\n'
        + data
        + marker
        + b"--\r\n"
    )
    if fault == "broken":
        value = value.replace(b"--boundary", b"--other", 1)
    if fault == "extra":
        value += marker
    if fault == "oversized":
        value = b"x" * (MAX_CHUNK_BYTES + 1)
    if fault == "truncated":
        value = value[:-5]
    if fault == "digest":
        value = value.replace(data, b"other")
    if fault == "part":
        value = value.replace(b'name="payload"', b'name="wrong"')
    closed = asyncio.Event()

    async def fragmented() -> AsyncGenerator[bytes, None]:
        try:
            if fault == "oversized":
                yield value
            else:
                for i in range(0, len(value), 3):
                    yield value[i : i + 3]
        finally:
            closed.set()

    body = RequestUploadBody(
        "multipart/form-data; boundary=boundary", fragmented(), MAX_CHUNK_BYTES
    )

    async def read_part() -> None:
        async with body:
            part = await body.open()
            assert not isinstance(part, RequestUploadRecovery)
            await part.read(len(data))
            await part.read(1)

    with pytest.raises(RequestUploadBodyRejected):
        await read_part()
    assert closed.is_set()


@pytest.mark.asyncio
async def test_application_does_not_activate_the_embedded_transfer_receiver(
    database: Database, claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange]
) -> None:
    case, _, app = claim_api
    original = asyncio.current_task()
    assert original is not None
    binding = EmbeddedWorkerBinding(
        original,
        case.principal,
        case.query.incarnation_id,
        case.query.execution_domain_id,
    )
    client = binding.client(app, BEARER)
    try:
        result = await client.claim_worker(case.query.worker_id, request(case))
        assert result.claim is not None
        before = await state(database)
        transfer = transfer_for(result.claim, case.identifiers.new())
        source = TransferSource(transfer.payload)

        with pytest.raises(ApiError) as refused:
            await client.transfer_request(transfer.attempt, transfer.data, source)
    finally:
        await binding.aclose()

    assert refused.value.status == 404
    assert not source.reads
    assert source.closes == 1
    assert before == await state(database)
