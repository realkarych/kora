import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from kora.api.agent_execution import AgentExecution
from kora.api.exchange import ApiExchange
from kora.api.worker_agent_http import (
    WorkerAgentHttpRoute,
    create_worker_agent_application,
)
from kora.client.errors import ApiError, ClientError, Failure
from kora.client.team_http_worker import WORKER_AUTH_VARIABLE, TeamHttpWorkerClient
from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt
from kora.models.first_agent import prepare_team_request
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RunResult
from kora.models.team_http_worker import (
    MAX_COMPLETE_REQUEST_BYTES,
    MAX_SEAL_REQUEST_BYTES,
    MAX_SESSION_JSON_BYTES,
    MAX_SUMMARY_JSON_BYTES,
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WorkerAgentCompleteRequest,
    WorkerAgentResultPayload,
    WorkerAgentSealRequest,
)
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_usage import UsageReport
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal_result import prepare_codex_artifacts
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.team_service import TeamService
from kora.standalone.team_worker import TeamWorker
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.client.support import running_app
from tests.db.seed import Seeder
from tests.plugins.authentication.test_oidc import SUBJECT, client, signer
from tests.team_authorization.test_team_worker import ANSWER, TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "preparer",
    "signer",
    "storage_dir",
]


@dataclass(frozen=True, slots=True)
class HttpWorkerHarness:
    origin: str
    worker: TeamWorker
    browser: httpx.AsyncClient
    claim: WorkerClaim
    payload: bytes
    request_digest: str
    graph_id: str
    run_id: str
    version_id: str
    user_token: str

    def seal_request(
        self,
        *,
        worker_id: str | None = None,
        execution_domain_id: str | None = None,
        lease_epoch: int | None = None,
        request_digest: str | None = None,
    ) -> WorkerAgentSealRequest:
        grant = self.claim.current_grant
        return WorkerAgentSealRequest(
            worker_id=grant.worker_id if worker_id is None else worker_id,
            incarnation_id=grant.incarnation_id,
            execution_domain_id=(
                grant.execution_domain_id
                if execution_domain_id is None
                else execution_domain_id
            ),
            dispatcher_id=grant.dispatcher_id,
            lease_epoch=grant.lease_epoch if lease_epoch is None else lease_epoch,
            request_digest=(
                self.request_digest if request_digest is None else request_digest
            ),
        )

    def complete_request(
        self,
        *,
        result: WorkerAgentResultPayload | None = None,
        error_class: str | None = None,
        worker_id: str | None = None,
        execution_domain_id: str | None = None,
        lease_epoch: int | None = None,
        request_digest: str | None = None,
    ) -> WorkerAgentCompleteRequest:
        grant = self.claim.current_grant
        payload: dict[str, object] = {
            "worker_id": grant.worker_id if worker_id is None else worker_id,
            "incarnation_id": grant.incarnation_id,
            "execution_domain_id": (
                grant.execution_domain_id
                if execution_domain_id is None
                else execution_domain_id
            ),
            "dispatcher_id": grant.dispatcher_id,
            "lease_epoch": grant.lease_epoch if lease_epoch is None else lease_epoch,
            "request_digest": (
                self.request_digest if request_digest is None else request_digest
            ),
        }
        if result is not None:
            payload["result"] = result.model_dump(mode="json")
        if error_class is not None:
            payload["error_class"] = error_class
        return WorkerAgentCompleteRequest.model_validate(payload)


def _worker_app(case: TeamCase, worker: TeamWorker) -> ApiExchange:
    service = case.service
    execution = AgentExecution(
        service.database,
        service.clock,
        service.identifiers,
        service.profile.limits,
        service.records,
        team=worker.execution,
    )
    route = WorkerAgentHttpRoute(
        database=service.database,
        authenticator=StaticTokenAuthenticator({}, service.database),
        execution=execution,
        store=service.records.storage,
        prepare_request=lambda item: (
            prepare_team_request(
                item, worker.installation, version=CODEX_VERSION
            ).payload
        ),
        runtimes={"local": service.capabilities},
        limits=service.profile.limits,
        clock=service.clock,
        diagnostics=service.diagnostics,
    )
    return create_worker_agent_application(route, service.identifiers.new)


@asynccontextmanager
async def _open_harness(case: TeamCase) -> AsyncGenerator[HttpWorkerHarness]:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        user_token = operator["authorization"].removeprefix("Bearer ")
        graph_id, version_id = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version_id)
        async with asyncio.timeout(30):
            claim = await worker.next_claim()
        payload = prepare_team_request(
            claim, worker.installation, version=CODEX_VERSION
        ).payload
        digest = sha256(payload).hexdigest()
        app = _worker_app(case, worker)
        async with running_app(app) as origin:
            yield HttpWorkerHarness(
                origin=origin,
                worker=worker,
                browser=browser,
                claim=claim,
                payload=payload,
                request_digest=digest,
                graph_id=graph_id,
                run_id=run_id,
                version_id=version_id,
                user_token=user_token,
            )


async def _run_turn_and_report(
    case: TeamCase, harness: HttpWorkerHarness
) -> WorkerAgentResultPayload:
    grant = harness.claim.current_grant
    attempt_id = harness.claim.attempt_id

    async def authorize() -> None:
        return None

    started = case.service.clock.monotonic_ns()
    turn = await case.runner.run(
        harness.payload,
        grant,
        harness.claim.grant_history,
        deadline=asyncio.get_running_loop().time() + 30.0,
        stop=harness.worker.stop,
        authorize=authorize,
    )
    duration_ms = (case.service.clock.monotonic_ns() - started) // 1_000_000
    await harness.worker.client.report_usage(
        attempt_id,
        UsageReport(
            lease_epoch=grant.lease_epoch,
            dispatcher_id=grant.dispatcher_id,
            rows=turn.session.usage,
            coverage=turn.session.usage_coverage,
        ),
    )
    closed = await harness.worker.client.heartbeat_attempt(
        attempt_id,
        WorkerHeartbeat(
            lease_epoch=grant.lease_epoch,
            dispatcher_id=grant.dispatcher_id,
            evidence=turn.closure,
            grant_history_complete=harness.claim.grant_history,
        ),
    )
    assert "report_result" in closed.permitted_actions
    prepared = prepare_codex_artifacts(
        turn.session,
        model=turn.model,
        price=harness.claim.price_table,
        worker_id=grant.worker_id,
        attempt_id=attempt_id,
        node_path=harness.claim.node_path,
        duration_ms=duration_ms,
        request_digest="sha256:" + harness.request_digest,
    )
    return WorkerAgentResultPayload(
        summary=OpaqueObject(prepared.summary),
        session=OpaqueObject(prepared.session),
        model=prepared.model,
        source_binding_digest=prepared.source_binding_digest,
    )


@pytest.mark.asyncio
async def test_http_worker_seals_completes_and_persists_result_across_reconnect(
    case: TeamCase,
    storage_dir: Path,
) -> None:
    async with _open_harness(case) as harness:
        viewer = await case.login(harness.browser, "colleague")
        attempt_id = harness.claim.attempt_id
        path = f"/api/v1/namespaces/default/runs/{harness.run_id}/result"

        async with TeamHttpWorkerClient.from_environment(
            harness.origin, {WORKER_AUTH_VARIABLE: BEARER}
        ) as seal_client:
            sealed = await seal_client.seal(attempt_id, harness.seal_request())
        result_payload = await _run_turn_and_report(case, harness)
        async with TeamHttpWorkerClient.from_environment(
            harness.origin, {WORKER_AUTH_VARIABLE: BEARER}
        ) as complete_client:
            completed = await complete_client.complete(
                attempt_id, harness.complete_request(result=result_payload)
            )
        saved = await harness.browser.get(path, headers=viewer)

        assert sealed.accepted == "seal"
        assert sealed.attempt_id == attempt_id
        assert sealed.request_digest == harness.request_digest
        assert completed.accepted == "complete"
        assert completed.attempt_id == attempt_id
        assert completed.request_digest == harness.request_digest
        assert completed.outcome == "succeeded"
        assert saved.status_code == 200, saved.text
        run_id = harness.run_id
        version_id = harness.version_id
    reopened_db = Database(case.service.database.settings)
    try:
        restarted = TeamService(
            reopened_db,
            case.service.namespace_id,
            storage_dir / "store",
            case.service.clock,
            case.service.diagnostics,
        )
        app = await case.routes(restarted)
        async with (
            lifespan(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=ORIGIN,
                trust_env=False,
            ) as browser,
        ):
            reopened = await browser.get(path, headers=viewer)
    finally:
        await reopened_db.close()

    assert reopened.status_code == 200
    assert reopened.content == saved.content
    parsed = RunResult.model_validate_json(reopened.content)
    assert parsed.run_id == run_id
    assert parsed.graph_version_id == version_id
    assert parsed.output == ANSWER
    assert len(parsed.usage) == 1
    assert parsed.usage[0].billing_class == "api_key"


@pytest.mark.asyncio
async def test_http_worker_rejects_user_token_and_missing_or_unknown_bearer(
    case: TeamCase,
) -> None:
    async with _open_harness(case) as harness:
        attempt_id = harness.claim.attempt_id
        seal_req = harness.seal_request()
        api_user_token = "u" * 48
        unknown_token = "z" * 48
        seal_url = harness.origin + WORKER_AGENT_SEAL_PATH.format(attempt_id=attempt_id)
        async with case.service.database.transaction() as writer:
            await Seeder(writer).token(
                sha256(api_user_token.encode("ascii")).hexdigest(),
                kind="user",
                owner="user-owner",
            )

        async with TeamHttpWorkerClient(
            harness.origin, api_user_token
        ) as api_user_client:
            with pytest.raises(ApiError) as api_user_err:
                await api_user_client.seal(attempt_id, seal_req)
        async with TeamHttpWorkerClient(
            harness.origin, harness.user_token
        ) as user_client:
            with pytest.raises(ApiError) as user_err:
                await user_client.seal(attempt_id, seal_req)
        async with TeamHttpWorkerClient(
            harness.origin, unknown_token
        ) as unknown_client:
            with pytest.raises(ApiError) as unknown_err:
                await unknown_client.seal(attempt_id, seal_req)
        async with httpx.AsyncClient(trust_env=False) as raw_client:
            missing = await raw_client.post(
                seal_url,
                json=seal_req.model_dump(mode="json"),
            )
        async with case.service.database.read_transaction() as reader:
            execution_request = await reader.scalar(select(attempt.c.execution_request))

        assert api_user_err.value.status == 403
        assert api_user_err.value.code == "API005"
        assert api_user_err.value.__context__ is None
        assert api_user_err.value.__cause__ is None
        assert api_user_token not in str(api_user_err.value)
        assert user_err.value.status == 401
        assert user_err.value.code == "API009"
        assert user_err.value.__context__ is None
        assert user_err.value.__cause__ is None
        assert harness.user_token not in str(user_err.value)
        assert unknown_err.value.status == 401
        assert unknown_err.value.code == "API009"
        assert unknown_err.value.__context__ is None
        assert unknown_err.value.__cause__ is None
        assert unknown_token not in str(unknown_err.value)
        assert missing.status_code == 401
        assert missing.headers.get("www-authenticate") == "Bearer"
        assert execution_request is None


@pytest.mark.asyncio
async def test_http_worker_rejects_mismatched_binding_and_request_digest(
    case: TeamCase,
) -> None:
    async with _open_harness(case) as harness:
        attempt_id = harness.claim.attempt_id
        bad_digest = "0" * 64

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            with pytest.raises(ApiError) as bad_worker:
                await worker_client.seal(
                    attempt_id, harness.seal_request(worker_id="other-worker")
                )
            with pytest.raises(ApiError) as bad_domain:
                await worker_client.seal(
                    attempt_id, harness.seal_request(execution_domain_id="other-domain")
                )
            with pytest.raises(ApiError) as bad_epoch:
                await worker_client.seal(
                    attempt_id,
                    harness.seal_request(lease_epoch=harness.claim.lease_epoch + 1),
                )
            with pytest.raises(ApiError) as bad_seal_digest:
                await worker_client.seal(
                    attempt_id, harness.seal_request(request_digest=bad_digest)
                )
            sealed = await worker_client.seal(attempt_id, harness.seal_request())
            result_payload = await _run_turn_and_report(case, harness)
            with pytest.raises(ApiError) as bad_complete_digest:
                await worker_client.complete(
                    attempt_id,
                    harness.complete_request(
                        result=result_payload, request_digest=bad_digest
                    ),
                )
        async with case.service.database.read_transaction() as reader:
            status = await reader.scalar(select(attempt.c.status))
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )

        assert bad_worker.value.status == 403
        assert bad_domain.value.status == 403
        assert bad_epoch.value.status == 409
        assert bad_seal_digest.value.status == 409
        assert sealed.accepted == "seal"
        assert bad_complete_digest.value.status == 409
        assert status == "claimed"
        assert count == 0


@pytest.mark.asyncio
async def test_http_worker_refuses_disabled_graph_account_on_seal(
    case: TeamCase,
) -> None:
    async with _open_harness(case) as harness:
        attempt_id = harness.claim.attempt_id
        await case.enable(harness.graph_id, False)

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            with pytest.raises(ApiError) as rejected:
                await worker_client.seal(attempt_id, harness.seal_request())
        async with case.service.database.read_transaction() as reader:
            execution_request = await reader.scalar(select(attempt.c.execution_request))

        assert rejected.value.status == 409
        assert execution_request is None


@pytest.mark.asyncio
async def test_http_worker_fails_if_graph_account_disabled_before_complete(
    case: TeamCase,
) -> None:
    async with _open_harness(case) as harness:
        attempt_id = harness.claim.attempt_id

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            await worker_client.seal(attempt_id, harness.seal_request())
            result_payload = await _run_turn_and_report(case, harness)
            await case.enable(harness.graph_id, False)
            completed = await worker_client.complete(
                attempt_id, harness.complete_request(result=result_payload)
            )
        async with case.service.database.read_transaction() as reader:
            status = await reader.scalar(select(attempt.c.status))
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )

        assert completed.outcome == "failed"
        assert status == "failed"
        assert count == 0


@pytest.mark.asyncio
async def test_http_worker_completes_with_error_class(
    case: TeamCase,
) -> None:
    async with _open_harness(case) as harness:
        attempt_id = harness.claim.attempt_id

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            await worker_client.seal(attempt_id, harness.seal_request())
            await _run_turn_and_report(case, harness)
            completed = await worker_client.complete(
                attempt_id, harness.complete_request(error_class="harness_error")
            )
        async with case.service.database.read_transaction() as reader:
            status = await reader.scalar(select(attempt.c.status))
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )

        assert completed.accepted == "complete"
        assert completed.outcome == "failed"
        assert status == "failed"
        assert count == 0


@pytest.mark.asyncio
async def test_http_worker_rejects_oversized_and_malformed_json_payloads(
    case: TeamCase,
) -> None:
    async with _open_harness(case) as harness:
        attempt_id = harness.claim.attempt_id
        seal_url = harness.origin + WORKER_AGENT_SEAL_PATH.format(attempt_id=attempt_id)
        complete_url = harness.origin + WORKER_AGENT_COMPLETE_PATH.format(
            attempt_id=attempt_id
        )
        headers = {
            "Authorization": f"Bearer {BEARER}",
            "Content-Type": "application/json",
        }
        oversized_seal = b'{"pad":"' + b"x" * MAX_SEAL_REQUEST_BYTES + b'"}'
        oversized_complete = b'{"pad":"' + b"x" * MAX_COMPLETE_REQUEST_BYTES + b'"}'
        extra_field = harness.seal_request().model_dump(mode="json") | {"extra": True}

        async with httpx.AsyncClient(trust_env=False) as raw_client:
            seal_resp = await raw_client.post(
                seal_url, content=oversized_seal, headers=headers
            )
            complete_resp = await raw_client.post(
                complete_url, content=oversized_complete, headers=headers
            )
            extra_resp = await raw_client.post(
                seal_url, content=json.dumps(extra_field), headers=headers
            )
        with pytest.raises(ValidationError):
            WorkerAgentResultPayload(
                summary=OpaqueObject({"blob": "a" * (MAX_SUMMARY_JSON_BYTES + 1)}),
                session=OpaqueObject({}),
                model="fixture",
                source_binding_digest="a" * 64,
            )
        with pytest.raises(ValidationError):
            WorkerAgentResultPayload(
                summary=OpaqueObject({}),
                session=OpaqueObject({"blob": "a" * (MAX_SESSION_JSON_BYTES + 1)}),
                model="fixture",
                source_binding_digest="a" * 64,
            )
        with pytest.raises(ValidationError):
            WorkerAgentCompleteRequest.model_validate(
                harness.seal_request().model_dump(mode="json")
            )
        with pytest.raises(ValidationError):
            WorkerAgentCompleteRequest.model_validate(
                harness.seal_request().model_dump(mode="json")
                | {
                    "error_class": "harness_error",
                    "result": {
                        "summary": {},
                        "session": {},
                        "model": "fixture",
                        "source_binding_digest": "a" * 64,
                    },
                }
            )

        assert seal_resp.status_code == 422
        assert complete_resp.status_code == 422
        assert extra_resp.status_code == 422


@pytest.mark.asyncio
async def test_http_worker_client_redacts_secrets_and_enforces_response_bounds() -> (
    None
):
    credential = "fixture-worker-bearer-12345"

    async def echo_token(request: Request) -> Response:
        return Response(
            content=json.dumps({"echo": credential}).encode("utf-8"),
            status_code=401,
            media_type="application/json",
        )

    async def huge_body(request: Request) -> Response:
        return Response(
            content=b'{"pad":"' + b"x" * 8192 + b'"}',
            status_code=200,
            media_type="application/json",
        )

    echo_app = Starlette(
        routes=[
            Route(
                WORKER_AGENT_SEAL_PATH,
                echo_token,
                methods=["POST"],
            ),
            Route(
                WORKER_AGENT_COMPLETE_PATH,
                huge_body,
                methods=["POST"],
            ),
        ]
    )
    seal_req = WorkerAgentSealRequest(
        worker_id="worker-1",
        incarnation_id="inc-1",
        execution_domain_id="domain-1",
        dispatcher_id="disp-1",
        lease_epoch=1,
        request_digest="a" * 64,
    )
    complete_req = WorkerAgentCompleteRequest(
        worker_id="worker-1",
        incarnation_id="inc-1",
        execution_domain_id="domain-1",
        dispatcher_id="disp-1",
        lease_epoch=1,
        request_digest="a" * 64,
        error_class="harness_error",
    )

    with pytest.raises(ValueError, match="KORA_WORKER_TOKEN") as missing_env:
        TeamHttpWorkerClient.from_environment("http://127.0.0.1:8080", {})
    with pytest.raises(ClientError) as bad_origin:
        TeamHttpWorkerClient("http://example.com", credential)
    with pytest.raises(ClientError) as bad_proxy:
        TeamHttpWorkerClient(
            "http://127.0.0.1:8080", credential, proxy="http://127.0.0.1:9999"
        )
    async with (
        running_app(echo_app) as origin,
        TeamHttpWorkerClient(origin, credential) as worker_client,
    ):
        client_repr = repr(worker_client)
        with pytest.raises(ClientError) as echoed:
            await worker_client.seal("att-1", seal_req)
        with pytest.raises(ClientError) as oversized:
            await worker_client.complete("att-1", complete_req)

    assert credential not in client_repr
    assert missing_env.value.__context__ is None
    assert bad_origin.value.reason is Failure.DESTINATION_POLICY
    assert bad_origin.value.__context__ is None
    assert bad_proxy.value.reason is Failure.PROXY_POLICY
    assert bad_proxy.value.__context__ is None
    assert echoed.value.reason is Failure.STATUS_ENVELOPE
    assert echoed.value.__context__ is None
    assert echoed.value.__cause__ is None
    assert credential not in str(echoed.value)
    assert oversized.value.reason is Failure.RESPONSE_LIMIT
    assert oversized.value.__context__ is None
    assert oversized.value.__cause__ is None
