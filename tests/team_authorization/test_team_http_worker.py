import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.exchange import ApiExchange
from kora.api.worker_agent_http import (
    WorkerAgentHttpRoute,
    WorkerAgentStore,
    create_worker_agent_application,
)
from kora.client.errors import ApiError, ClientError, Failure
from kora.client.team_http_worker import WORKER_AUTH_VARIABLE, TeamHttpWorkerClient
from kora.db.connection import Database
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_patch,
    namespace,
    usage_record,
)
from kora.engine.agent_records import AgentArtifact
from kora.ir import ErrorClass
from kora.ir.agent_session import AgentSession
from kora.ir.json import JsonObject
from kora.ir.structured_json import encode_snapshot
from kora.models.errors import ApiErrorEnvelope
from kora.models.first_agent import prepare_team_request
from kora.models.graphs import OpaqueObject
from kora.models.run_events import RunEventPage
from kora.models.run_patches import MAX_PATCH_BYTES
from kora.models.run_result import RunResult
from kora.models.team_http_worker import (
    MAX_COMPLETE_REQUEST_BYTES,
    MAX_SEAL_REQUEST_BYTES,
    MAX_SESSION_JSON_BYTES,
    MAX_SUMMARY_JSON_BYTES,
    MAX_WORKER_AGENT_RESPONSE_BYTES,
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WorkerAgentCompleteRequest,
    WorkerAgentResultPayload,
    WorkerAgentSealRequest,
    WorkerPatch,
)
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_usage import UsageReport
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.harness.codex.personal_result import (
    prepare_agent_artifacts,
    source_digest,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.team_service import TeamService
from kora.standalone.team_worker import TeamTurn, TeamWorker
from kora.standalone.worker_cancellation import cancelled_completion
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.client.support import running_app
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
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


class _RecordingStore:
    def __init__(
        self,
        inner: WorkerAgentStore,
        *,
        save_error: Exception | None = None,
    ) -> None:
        self._inner = inner
        self._save_error = save_error
        self.save_request_calls = 0
        self.save_calls = 0

    async def save_request(
        self, ctx: ProtocolContext, claim: WorkerClaim, request: bytes
    ) -> ClaimRequestDescriptor:
        self.save_request_calls += 1
        return await self._inner.save_request(ctx, claim, request)

    async def save(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        summary: JsonObject,
        session: JsonObject,
        *,
        model: str,
        source_binding_digest: str,
    ) -> tuple[AgentArtifact, AgentArtifact]:
        self.save_calls += 1
        if self._save_error is not None:
            raise self._save_error
        return await self._inner.save(
            ctx,
            claim,
            summary,
            session,
            model=model,
            source_binding_digest=source_binding_digest,
        )


def _worker_app(
    case: TeamCase,
    worker: TeamWorker,
    *,
    store: WorkerAgentStore | None = None,
) -> ApiExchange:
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
        store=service.records.storage if store is None else store,
        prepare_request=lambda item: (
            prepare_team_request(
                item,
                worker.installation,
                version=worker.channel.version,
                harness=worker.channel.harness,
            ).payload
        ),
        runtimes={"local": service.capabilities},
        limits=service.profile.limits,
        clock=service.clock,
        diagnostics=service.diagnostics,
    )
    return create_worker_agent_application(route, service.identifiers.new)


@asynccontextmanager
async def open_http_worker(
    case: TeamCase, *, store: WorkerAgentStore | None = None
) -> AsyncGenerator[HttpWorkerHarness]:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        user_token = operator["authorization"].removeprefix("Bearer ")
        graph_id, version_id = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version_id)
        async with asyncio.timeout(30):
            claim = await worker.next_claim()
        payload = prepare_team_request(
            claim,
            worker.installation,
            version=worker.channel.version,
            harness=worker.channel.harness,
        ).payload
        digest = sha256(payload).hexdigest()
        app = _worker_app(case, worker, store=store)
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


async def report_http_turn(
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
    assert isinstance(turn, TeamTurn)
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
    prepared = prepare_agent_artifacts(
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
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_http_worker_seals_completes_and_persists_result_across_reconnect(
    case: TeamCase,
    storage_dir: Path,
) -> None:
    async with open_http_worker(case) as harness:
        viewer = await case.login(harness.browser, "colleague")
        attempt_id = harness.claim.attempt_id
        path = f"/api/v1/namespaces/default/runs/{harness.run_id}/result"

        async with TeamHttpWorkerClient.from_environment(
            harness.origin, {WORKER_AUTH_VARIABLE: BEARER}
        ) as seal_client:
            sealed = await seal_client.seal(attempt_id, harness.seal_request())
        result_payload = await report_http_turn(case, harness)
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
            harness=case.service.harness,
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
async def test_worker_cannot_attach_patch_to_an_unnegotiated_turn(
    case: TeamCase,
) -> None:
    service = case.service
    store = _RecordingStore(service.records.storage)
    async with open_http_worker(case, store=store) as harness:
        identity = harness.claim.attempt_id
        async with TeamHttpWorkerClient(harness.origin, BEARER) as http:
            sealed = await http.seal(identity, harness.seal_request())
            result = await report_http_turn(case, harness)
            request = harness.complete_request(result=result)
            patch = WorkerPatch.capture(identity, "b" * 40, b"private-edit", "store")
            unsolicited = WorkerAgentCompleteRequest.model_validate(
                {**request.model_dump(), "patch": patch}
            )

            with pytest.raises(ApiError) as refused:
                await http.complete(identity, unsolicited)
            async with service.database.read_snapshot() as reader:
                status = await reader.scalar(select(attempt.c.status))
                row = await reader.scalar(select(attempt_patch.c.attempt_id))
            writes = store.save_calls
            completed = await http.complete(identity, request)

    assert "patch_mode" not in sealed.model_dump()
    assert "patch" not in request.model_dump()
    assert refused.value.status == 409
    assert status == "claimed"
    assert row is None
    assert writes == 0
    assert completed.outcome == "succeeded"
    assert store.save_calls == 1


@pytest.mark.asyncio
async def test_patch_is_bound_to_git_claim_and_negotiated_storage(
    case: TeamCase,
) -> None:
    service = case.service
    async with open_http_worker(case) as harness:
        identity = harness.claim.attempt_id
        async with TeamHttpWorkerClient(harness.origin, BEARER) as http:
            await http.seal(identity, harness.seal_request())
        async with service.database.read_snapshot() as reader:
            descriptor = ClaimRequestDescriptor.model_validate(
                await reader.scalar(select(attempt.c.execution_request))
            )
        config = {
            "workspace": {"repo": "site", "rev": "b" * 40},
            "harness": "codex",
            "output_schema": {},
            "prompt": "Update the fee",
        }
        claim = WorkerClaim.model_validate(
            {**harness.claim.model_dump(), "resolved_config": config}
        )
        pin = ClaimRequestDescriptor.model_validate(
            {**descriptor.model_dump(), "patch_mode": "store"}
        )
        info = ClaimRequestDescriptor.model_validate(
            {**descriptor.model_dump(), "patch_mode": "metadata"}
        )

        def execution(enabled: bool) -> AgentExecution:
            return AgentExecution(
                service.database,
                service.clock,
                service.identifiers,
                service.profile.limits,
                service.records,
                team=replace(
                    harness.worker.execution, local_team=True, store_patches=enabled
                ),
            )

        data = b"fee 250"
        patch = WorkerPatch.capture(identity, "b" * 40, data, "store")
        metadata = WorkerPatch.capture(identity, "b" * 40, data, "metadata")
        enabled = execution(True)
        disabled = execution(False)

        stored = enabled.prepare_patch(claim, pin, patch)
        local = disabled.prepare_patch(claim, info, metadata)
        previous = enabled.prepare_patch(claim, descriptor, None)
        for mismatch in (
            {"attempt_id": service.identifiers.new()},
            {"base_rev": "a" * 40},
            {"sha256": "0" * 64},
            {"size_bytes": 3},
            {"payload_base64": "not valid"},
        ):
            wrong = WorkerPatch.model_validate({**patch.model_dump(), **mismatch})
            with pytest.raises(
                ValueError, match="agent execution was refused|Invalid patch"
            ):
                enabled.prepare_patch(claim, pin, wrong)
        with pytest.raises(AgentExecutionRefused):
            enabled.prepare_patch(harness.claim, pin, patch)
        with pytest.raises(AgentExecutionRefused):
            enabled.prepare_patch(claim, pin, None)
        with pytest.raises(AgentExecutionRefused):
            disabled.prepare_patch(claim, pin, patch)
        with pytest.raises(ValueError, match="Invalid patch receipt"):
            enabled.prepare_patch(claim, info, patch)
        with pytest.raises(ValueError, match="Invalid patch receipt"):
            enabled.prepare_patch(claim, pin, metadata)

    assert stored is not None
    assert stored.payload == data
    assert local is not None
    assert local.payload is None
    assert "payload_base64" not in metadata.model_dump()
    assert previous is None


@pytest.mark.parametrize("size", [0, MAX_PATCH_BYTES])
def test_worker_patch_limit_and_canonical_bytes(size: int) -> None:
    identity = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    rev = "1" * 64
    data = bytes(size)

    patch = WorkerPatch.capture(identity, rev, data, "store")
    receipt = WorkerPatch.model_validate_json(patch.model_dump_json())
    with pytest.raises(ValidationError):
        WorkerPatch.capture(identity, rev, bytes(MAX_PATCH_BYTES + 1), "metadata")
    with pytest.raises(ValueError, match="Invalid patch content"):
        WorkerPatch(
            attempt_id=identity,
            base_rev=rev,
            size_bytes=1,
            sha256=sha256(b"a").hexdigest(),
            payload_base64="YR==",
        ).checked_payload("store")

    assert receipt.checked_payload("store") == data
    assert receipt.payload_base64 is not None
    assert "payload_base64" not in repr(receipt)


@pytest.mark.asyncio
async def test_http_worker_rejects_user_token_and_missing_or_unknown_bearer(
    case: TeamCase,
) -> None:
    async with open_http_worker(case) as harness:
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
        envelope = ApiErrorEnvelope.model_validate_json(api_user_err.value.content)
        assert api_user_err.value.correlation.request_id == envelope.error.request_id
        assert api_user_err.value.correlation.replayed_request_id is None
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
    async with open_http_worker(case) as harness:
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
            result_payload = await report_http_turn(case, harness)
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
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_http_worker_refuses_disabled_graph_account_on_seal(
    case: TeamCase,
) -> None:
    async with open_http_worker(case) as harness:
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
    async with open_http_worker(case) as harness:
        attempt_id = harness.claim.attempt_id

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            await worker_client.seal(attempt_id, harness.seal_request())
            result_payload = await report_http_turn(case, harness)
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
    async with open_http_worker(case) as harness:
        attempt_id = harness.claim.attempt_id

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            await worker_client.seal(attempt_id, harness.seal_request())
            await report_http_turn(case, harness)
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
    async with open_http_worker(case) as harness:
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
async def test_http_worker_rejects_malformed_requests_and_ineligible_transitions(
    case: TeamCase,
) -> None:
    recorder = _RecordingStore(case.service.records.storage)
    async with open_http_worker(case, store=recorder) as harness:
        attempt_id = harness.claim.attempt_id
        seal_url = harness.origin + WORKER_AGENT_SEAL_PATH.format(attempt_id=attempt_id)
        bad_id_url = harness.origin + WORKER_AGENT_SEAL_PATH.format(
            attempt_id="not-a-ulid!"
        )
        json_headers = {
            "Authorization": f"Bearer {BEARER}",
            "Content-Type": "application/json",
        }
        text_headers = {
            "Authorization": f"Bearer {BEARER}",
            "Content-Type": "text/plain",
        }
        body = json.dumps(harness.seal_request().model_dump(mode="json"))

        async with httpx.AsyncClient(trust_env=False) as raw_client:
            malformed = await raw_client.post(
                seal_url, content=b"{not json", headers=json_headers
            )
            duplicate = await raw_client.post(
                seal_url, content=b'{"a":1,"a":2}', headers=json_headers
            )
            nan_body = await raw_client.post(
                seal_url, content=b'{"lease_epoch":NaN}', headers=json_headers
            )
            wrong_type = await raw_client.post(
                seal_url, content=body, headers=text_headers
            )
            with_query = await raw_client.post(
                seal_url + "?extra=1", content=body, headers=json_headers
            )
            bad_id = await raw_client.post(
                bad_id_url, content=body, headers=json_headers
            )
        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            with pytest.raises(ApiError) as complete_unsealed:
                await worker_client.complete(
                    attempt_id, harness.complete_request(error_class="harness_error")
                )
            sealed = await worker_client.seal(attempt_id, harness.seal_request())
            with pytest.raises(ApiError) as seal_again:
                await worker_client.seal(attempt_id, harness.seal_request())
            with pytest.raises(ApiError) as complete_before_closure:
                await worker_client.complete(
                    attempt_id,
                    harness.complete_request(
                        result=WorkerAgentResultPayload(
                            summary=OpaqueObject({}),
                            session=OpaqueObject({}),
                            model="fixture",
                            source_binding_digest="a" * 64,
                        )
                    ),
                )

        assert malformed.status_code == 422
        assert duplicate.status_code == 422
        assert nan_body.status_code == 422
        assert wrong_type.status_code == 422
        assert with_query.status_code == 422
        assert bad_id.status_code == 422
        assert complete_unsealed.value.status == 409
        assert sealed.accepted == "seal"
        assert seal_again.value.status == 409
        assert complete_before_closure.value.status == 409
        assert recorder.save_request_calls == 1
        assert recorder.save_calls == 0


@pytest.mark.asyncio
async def test_http_worker_refuses_stopped_attempt_before_saving_request(
    case: TeamCase,
) -> None:
    recorder = _RecordingStore(case.service.records.storage)
    async with open_http_worker(case, store=recorder) as harness:
        attempt_id = harness.claim.attempt_id
        async with case.service.database.transaction() as writer:
            await writer.execute(
                attempt.update()
                .where(attempt.c.id == attempt_id)
                .values(execution_state="stopped")
            )

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            with pytest.raises(ApiError) as rejected:
                await worker_client.seal(attempt_id, harness.seal_request())

        assert rejected.value.status == 409
        assert recorder.save_request_calls == 0


@pytest.mark.asyncio
async def test_http_worker_completes_after_namespace_policy_changes_in_flight(
    case: TeamCase,
) -> None:
    async with open_http_worker(case) as harness:
        attempt_id = harness.claim.attempt_id

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            sealed = await worker_client.seal(attempt_id, harness.seal_request())
            async with case.service.database.transaction() as writer:
                await writer.execute(
                    update(namespace)
                    .where(namespace.c.id == case.service.namespace_id)
                    .values(
                        policy={"require_protected_execution": True},
                        policy_revision=namespace.c.policy_revision + 1,
                    )
                )
            result_payload = await report_http_turn(case, harness)
            completed = await worker_client.complete(
                attempt_id, harness.complete_request(result=result_payload)
            )
        async with case.service.database.read_transaction() as reader:
            status = await reader.scalar(select(attempt.c.status))
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )

        assert sealed.accepted == "seal"
        assert completed.outcome == "succeeded"
        assert status == "succeeded"
        assert count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_class"),
    [
        (ValueError("invalid artifact"), ErrorClass.ARTIFACT_INVALID.value),
        (
            KoraProtocolError("storage_down", "unavailable", True, {}),
            ErrorClass.INFRASTRUCTURE.value,
        ),
    ],
)
async def test_http_worker_maps_store_save_errors(
    case: TeamCase, failure: Exception, expected_class: str
) -> None:
    recorder = _RecordingStore(case.service.records.storage, save_error=failure)
    async with open_http_worker(case, store=recorder) as harness:
        attempt_id = harness.claim.attempt_id

        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            await worker_client.seal(attempt_id, harness.seal_request())
            result_payload = await report_http_turn(case, harness)
            completed = await worker_client.complete(
                attempt_id, harness.complete_request(result=result_payload)
            )
        async with case.service.database.read_transaction() as reader:
            row = (
                await reader.execute(
                    select(attempt.c.status, attempt.c.error_class).where(
                        attempt.c.id == attempt_id
                    )
                )
            ).one()
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )

        assert recorder.save_calls == 1
        assert completed.outcome == "failed"
        assert tuple(row) == ("failed", expected_class)
        assert count == 0


@pytest.mark.asyncio
async def test_http_worker_client_preserves_nested_nulls_and_enforces_policies(
    tmp_path: Path,
) -> None:
    captured: list[dict[str, object]] = []
    redirect_hits: list[str] = []
    credential = "fixture-worker-bearer-67890"

    async def capture_complete(request: Request) -> Response:
        body: dict[str, object] = json.loads(await request.body())
        captured.append(body)
        return Response(
            content=json.dumps(
                {
                    "accepted": "complete",
                    "attempt_id": "att-1",
                    "request_digest": "a" * 64,
                    "outcome": "succeeded",
                }
            ).encode("utf-8"),
            status_code=200,
            media_type="application/json",
        )

    async def gzip_response(request: Request) -> Response:
        return Response(
            content=b"{}",
            status_code=200,
            headers={"content-encoding": "gzip"},
            media_type="application/json",
        )

    async def redirect_response(request: Request) -> Response:
        return Response(
            status_code=307,
            headers={"location": "/redirected"},
        )

    async def redirected_target(request: Request) -> Response:
        redirect_hits.append(str(request.url))
        return Response(content=b"{}", status_code=200, media_type="application/json")

    async def mismatched_digest(request: Request) -> Response:
        return Response(
            content=json.dumps(
                {
                    "accepted": "seal",
                    "attempt_id": "att-1",
                    "request_digest": "b" * 64,
                }
            ).encode("utf-8"),
            status_code=200,
            media_type="application/json",
        )

    app = Starlette(
        routes=[
            Route(WORKER_AGENT_COMPLETE_PATH, capture_complete, methods=["POST"]),
            Route(
                "/api/v1/worker-agent/attempts/gzip/seal",
                gzip_response,
                methods=["POST"],
            ),
            Route(
                "/api/v1/worker-agent/attempts/redir/seal",
                redirect_response,
                methods=["POST"],
            ),
            Route(
                "/api/v1/worker-agent/attempts/mismatch/seal",
                mismatched_digest,
                methods=["POST"],
            ),
            Route("/redirected", redirected_target, methods=["POST", "GET"]),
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
        result=WorkerAgentResultPayload(
            summary=OpaqueObject({"k": None, "nested": {"inner": None, "v": 1}}),
            session=OpaqueObject({"session_id": None, "metadata": {"x": None}}),
            model="fixture",
            source_binding_digest="a" * 64,
        ),
    )

    with pytest.raises(ValueError, match="response limit") as bad_limit:
        TeamHttpWorkerClient(
            "http://127.0.0.1:8080",
            credential,
            response_limit=MAX_WORKER_AGENT_RESPONSE_BYTES + 1,
        )
    with pytest.raises(ClientError) as bad_ca:
        TeamHttpWorkerClient(
            "http://127.0.0.1:8080", credential, ca_bundle=tmp_path / "ca.pem"
        )
    async with (
        running_app(app) as origin,
        TeamHttpWorkerClient(origin, credential) as worker_client,
    ):
        completed = await worker_client.complete("att-1", complete_req)
        with pytest.raises(ClientError) as dot_err:
            await worker_client.seal(".", seal_req)
        with pytest.raises(ClientError) as dotdot_err:
            await worker_client.seal("..", seal_req)
        with pytest.raises(ClientError) as gzip_err:
            await worker_client.seal("gzip", seal_req)
        with pytest.raises(ClientError) as redir_err:
            await worker_client.seal("redir", seal_req)
        with pytest.raises(ClientError) as mismatch_err:
            await worker_client.seal("mismatch", seal_req)

    assert completed.outcome == "succeeded"
    assert len(captured) == 1
    assert "error_class" not in captured[0]
    assert captured[0]["result"] == {
        "summary": {"k": None, "nested": {"inner": None, "v": 1}},
        "session": {"session_id": None, "metadata": {"x": None}},
        "model": "fixture",
        "source_binding_digest": "a" * 64,
    }
    assert bad_limit.value.__context__ is None
    assert bad_ca.value.reason is Failure.DESTINATION_POLICY
    assert bad_ca.value.__context__ is None
    assert dot_err.value.reason is Failure.DESTINATION_POLICY
    assert dot_err.value.__context__ is None
    assert dotdot_err.value.reason is Failure.DESTINATION_POLICY
    assert dotdot_err.value.__context__ is None
    assert gzip_err.value.reason is Failure.STATUS_ENVELOPE
    assert gzip_err.value.__context__ is None
    assert redir_err.value.reason is Failure.STATUS_ENVELOPE
    assert redir_err.value.__context__ is None
    assert redirect_hits == []
    assert mismatch_err.value.reason is Failure.SCHEMA
    assert mismatch_err.value.__context__ is None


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


@pytest.mark.asyncio
async def test_late_completion_recognizes_only_the_exact_cancelled_grant(
    case: TeamCase,
) -> None:
    async with (
        open_http_worker(case) as harness,
        TeamHttpWorkerClient(harness.origin, BEARER) as worker,
    ):
        attempt_id = harness.claim.attempt_id
        await worker.seal(attempt_id, harness.seal_request())
        result = await report_http_turn(case, harness)
        headers = {"authorization": "Bearer " + harness.user_token}
        path = f"/api/v1/namespaces/default/runs/{harness.run_id}/cancel"
        page = await harness.browser.get(path + "-preview", headers=headers)
        expected = harness.complete_request(result=result)
        wrong = (
            harness.complete_request(result=result, request_digest="0" * 64),
            harness.complete_request(
                result=result, lease_epoch=harness.claim.lease_epoch + 1
            ),
            expected.model_copy(
                update={"dispatcher_id": case.service.identifiers.new()}
            ),
            expected.model_copy(
                update={"incarnation_id": case.service.identifiers.new()}
            ),
        )

        with pytest.raises(ApiError) as conflict:
            await worker.complete(attempt_id, wrong[0])
        receipt = await harness.browser.post(
            path, headers=headers, json={"revision": page.json()["revision"]}
        )
        mismatches: list[ApiError] = []
        for request in wrong:
            with pytest.raises(ApiError) as rejected:
                await worker.complete(attempt_id, request)
            mismatches.append(rejected.value)
        with pytest.raises(ApiError) as late:
            await worker.complete(attempt_id, expected)
        async with case.service.database.read_transaction() as reader:
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )

    assert receipt.json()["status"] == "cancelled"
    assert not cancelled_completion(conflict.value)
    assert all(not cancelled_completion(error) for error in mismatches)
    assert cancelled_completion(late.value)
    assert count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "failed",
        "turns",
        "harness",
        "incomplete",
        "denied",
        "version",
        "unknown_version",
    ],
)
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_http_success_requires_a_completed_tool_free_turn(
    case: TeamCase, change: str
) -> None:
    async with open_http_worker(case) as harness:
        viewer = await case.login(harness.browser, "colleague")
        path = f"/api/v1/namespaces/default/runs/{harness.run_id}"
        attempt_id = harness.claim.attempt_id
        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker_client:
            await worker_client.seal(attempt_id, harness.seal_request())
            result = await report_http_turn(case, harness)
            session = deepcopy(dict(result.session))
            if change == "failed":
                child(session, "metadata")["stop_reason"] = "failed"
            elif change == "turns":
                child(session, "metadata")["turns"] = 2
            elif change == "harness":
                child(session, "metadata")["harness"] = "claude_code"
            elif change in ("version", "unknown_version"):
                child(session, "metadata")["installed_version"] = (
                    "0.1.0" if change == "version" else None
                )
            elif change == "incomplete":
                child(session, "denials")["complete"] = False
            else:
                child(session, "denials")["total"] = 1
            payload = WorkerAgentResultPayload(
                summary=result.summary,
                session=OpaqueObject(session),
                model=result.model,
                source_binding_digest=source_digest(
                    attempt_id,
                    harness.claim.node_path,
                    "sha256:" + harness.request_digest,
                    result.model,
                    sha256(encode_snapshot(dict(result.summary))).hexdigest(),
                    sha256(AgentSession(session).canonical_bytes()).hexdigest(),
                ),
            )

            completed = await worker_client.complete(
                attempt_id, harness.complete_request(result=payload)
            )
        history = await harness.browser.get(path + "/events", headers=viewer)
        saved = await harness.browser.get(path + "/result", headers=viewer)
        async with case.service.database.read_transaction() as reader:
            status = await reader.scalar(select(attempt.c.status))
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
            usage = await reader.scalar(select(func.count()).select_from(usage_record))

    assert completed.outcome == "failed"
    assert status == "failed"
    assert count == 0
    assert usage == 1
    assert saved.status_code == 409
    assert saved.json()["error"]["details"]["reason"] == "run_failed"
    assert history.status_code == 200
    page = RunEventPage.model_validate_json(history.content)
    failed = [item for item in page.items if item.kind.endswith(".failed")]
    assert [item.kind for item in failed] == [
        "run.failed",
        "node.failed",
        "attempt.failed",
    ]
    assert all(item.reason == ErrorClass.ARTIFACT_INVALID for item in failed)
