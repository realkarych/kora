import asyncio
import json

import pytest
from starlette.types import Message, Receive, Scope, Send

from kora.api.exchange import ApiExchange, EmbeddedClaim, current_exchange
from kora.cel_eval.thread import Evaluator
from kora.client import ApiError, ClientError, KoraClient
from kora.client.errors import Failure, Outcome
from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.models.errors import ApiErrorCode
from kora.observability import Level, LoggingSettings
from kora.protocols.authentication import NamespaceGrant
from kora.standalone._embedded_worker import EmbeddedWorkerBinding
from tests.api.claim_support import (
    BEARER,
    authorize_claim_worker,
    claim_api,
    claim_application,
    request,
)
from tests.api.deployment_cases import evaluator
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import ClaimCase, claim_case, state
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["claim_api", "evaluator"]


@pytest.mark.asyncio
async def test_embedded_claim_recovers_after_response_loss(
    database: Database, evaluator: Evaluator
) -> None:
    worker = asyncio.current_task()
    assert worker is not None
    clock = AuthorityClock()
    case = await claim_case(database, evaluator)
    query = case.query
    await authorize_claim_worker(database, case)
    ledger = ConnectionLedger(database)
    binding = EmbeddedWorkerBinding(
        worker, case.principal, query.incarnation_id, query.execution_domain_id
    )
    exchanges: list[EmbeddedClaim | None] = []
    statuses: list[int] = []
    reused: list[bool] = []

    async def inherited() -> bool:
        proof = current_exchange().embedded_claim
        assert proof is not None
        return proof.live() or proof.authorize(
            case.principal, query.worker_id, request(case)
        )

    async def observe(scope: Scope, receive: Receive, send: Send) -> None:
        proof = current_exchange().embedded_claim
        exchanges.append(proof)
        if proof is not None:
            assert asyncio.current_task() is not worker
            assert proof.live()
            assert not await asyncio.create_task(inherited())

        async def deliver(message: Message) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
            elif message["type"] == "http.response.body" and len(exchanges) == 1:
                return
            await send(message)

        await app.application(scope, receive, deliver)
        if proof is not None:
            reused.append(
                proof.authorize(case.principal, query.worker_id, request(case))
            )

    with captured(
        "api", LoggingSettings(level=Level.DEBUG), "embedded-claim", clock.now
    ) as capture:
        app = claim_application(database, capture, clock, single_claim=True)
        observed = ApiExchange(observe, app.diagnostics, app.request_id)
        client = binding.client(observed, BEARER, diagnostics=capture.diagnostics)
        try:
            with pytest.raises(ClientError) as lost:
                await client.claim_worker(query.worker_id, request(case))
            assert lost.value.reason is Failure.STREAM
            assert lost.value.outcome is Outcome.UNKNOWN
            assert statuses == [200]
            assert ledger.outstanding == database.units_in_flight() == 0
            saved = await state(database)
            replayed = await client.claim_worker(query.worker_id, request(case))
            assert replayed.claim is not None
            assert replayed.claim.attempt_id == case.binding.attempt_id
            assert replayed.claim.run_id == case.binding.run.run_id
            assert len(saved["attempt_dispatcher"]) == 1
            grant = replayed.claim.current_grant
            assert grant.dispatcher_id == saved["attempt_dispatcher"][0]["id"]
            (basis,) = saved["attempt_first_claim_basis"]
            assert basis["dispatcher_id"] == grant.dispatcher_id
            assert all(
                basis[key] is None
                for key in (
                    "renderer_behavior_sha256",
                    "runtime_selection_id",
                    "runtime_selection_revision",
                    "vcs_selection_id",
                    "vcs_selection_revision",
                    "harness_selection_id",
                    "harness_selection_revision",
                )
            )
            assert saved == await state(database)
            async with KoraClient(
                "http://127.0.0.1", BEARER, asgi_app=observed
            ) as ordinary:
                copied = await asyncio.create_task(
                    ordinary.claim_worker(query.worker_id, request(case))
                )
                assert copied == replayed
            assert saved == await state(database)
        finally:
            await binding.aclose()
    assert statuses == [200, 200, 200]
    assert reused == [False, False]
    original, recovered, unbound = exchanges
    assert original is not None
    assert recovered is not None
    assert original is not recovered
    assert unbound is None
    assert not original.live()
    assert not recovered.live()
    assert not original.authorize(case.principal, query.worker_id, request(case))
    assert ledger.outstanding == database.units_in_flight() == 0
    records = capture.finish()
    assert [
        (r["level"], r["outcome"])
        for r in records
        if r["event"] == "client.request.completed"
    ] == [("WARNING", "client_error"), ("DEBUG", "ok")]
    assert [r["level"] for r in records if r["event"] == "api.request.completed"] == [
        "DEBUG",
        "DEBUG",
        "DEBUG",
    ]
    logs = json.dumps(records)
    for private in (
        BEARER,
        query.incarnation_id,
        query.execution_domain_id,
        "EmbeddedClaim",
        "execution_context",
    ):
        assert private not in logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["token", "namespace", "incarnation", "domain", "claim", "worker", "stopped"],
)
async def test_embedded_claim_rejects_mismatched_call_before_poll(
    database: Database,
    claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange],
    change: str,
) -> None:
    case, _, app = claim_api
    worker = asyncio.current_task()
    assert worker is not None
    principal = case.principal
    query = case.query
    if change == "token":
        principal = principal.model_copy(update={"token_id": "different-token"})
    if change == "namespace":
        other = NamespaceGrant(namespace_id="other", transcripts=False)
        principal = principal.model_copy(update={"namespaces": (other,)})
    binding = EmbeddedWorkerBinding(
        worker,
        principal,
        "other" if change == "incarnation" else query.incarnation_id,
        "other" if change == "domain" else query.execution_domain_id,
    )
    before = await state(database)

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if change == "stopped":
            binding.stop()

        async def selected() -> Message:
            message = await receive()
            if change == "claim" and message.get("body"):
                message["body"] = request(case, "claim-2").model_dump_json().encode()
            return message

        await app.application(scope, selected, send)

    client = binding.client(
        ApiExchange(dispatch, app.diagnostics, app.request_id), BEARER
    )
    try:
        worker_id = "other" if change == "worker" else query.worker_id
        with pytest.raises(ApiError) as refused:
            await client.claim_worker(worker_id, request(case))
        assert refused.value.code == ApiErrorCode.FORBIDDEN
        assert refused.value.status == 403
        assert before == await state(database)
    finally:
        await binding.aclose()


@pytest.mark.asyncio
async def test_nested_exchange_cannot_take_the_original_claim(
    database: Database, claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange]
) -> None:
    case, _, app = claim_api
    task = asyncio.current_task()
    assert task is not None
    query = case.query
    binding = EmbeddedWorkerBinding(
        task, case.principal, query.incarnation_id, query.execution_domain_id
    )
    before = await state(database)
    nested_status: list[int] = []
    unchanged: list[bool] = []

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        proof = current_exchange().embedded_claim
        assert proof is not None
        received: list[Message] = []

        async def record() -> Message:
            message = await receive()
            received.append(dict(message))
            return message

        async def replay() -> Message:
            if received:
                return received.pop(0)
            return await receive()

        async def observe(message: Message) -> None:
            if message["type"] == "http.response.start":
                nested_status.append(message["status"])

        await app.http_exchange(dict(scope), record, observe, proof)
        unchanged.append(before == await state(database))
        await app.application(scope, replay, send)

    client = binding.client(
        ApiExchange(dispatch, app.diagnostics, app.request_id), BEARER
    )
    try:
        try:
            result = await client.claim_worker(query.worker_id, request(case))
        finally:
            assert nested_status == [403]
            assert unchanged == [True]
        assert result.claim is not None
        assert result.claim.attempt_id == case.binding.attempt_id
    finally:
        await binding.aclose()
