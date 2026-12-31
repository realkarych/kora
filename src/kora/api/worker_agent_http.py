import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Protocol, cast

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.authentication import authenticate_route
from kora.api.errors import (
    RequestRejection,
    cancelled_grant_error,
    definitive_error,
    internal_error,
    request_rejection,
)
from kora.api.exchange import ApiExchange, current_exchange
from kora.api.graph_deployment_route import (
    BodyRejected,
    decode_json_body,
    read_bytes,
    read_json_body,
)
from kora.api.responses import error_response
from kora.db.claim_snapshot_reads import AcquiredClaimPolicy
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.claim_sources import acquire_claim_sources
from kora.db.connection import (
    WRITER_ENTRY_NATIVE_ERRORS,
    Database,
    DatabaseSnapshotRejected,
    require_snapshot_time,
)
from kora.db.first_claim_basis import (
    first_claim_basis_available,
    read_first_claim_basis,
)
from kora.db.identifiers import is_identifier
from kora.db.run_input_reads import RunInputField, acquire_run_input_on_connection
from kora.db.run_revisions import read_revision
from kora.db.standalone_worker import read_attempt_status
from kora.engine.agent_records import (
    AgentArtifact,
    ArtifactValidationError,
    checked_session_metadata,
    docker_session_image,
)
from kora.engine.claim_context import claim_target
from kora.engine.claim_material import ClaimRuntimeSelection, SelectedClaimNode
from kora.engine.claim_selection import ClaimDelivery, prepare_selected_claim
from kora.engine.claim_snapshot import (
    AcquiredClaimSnapshot,
    UnsupportedTeamPolicy,
    acquire_claim_policy,
    acquire_claim_price,
    prepare_claim_snapshot,
)
from kora.engine.claim_sources import decode_claim_sources
from kora.engine.deadline_records import (
    RecordedDeadlineBinding,
    prepare_deadline_record,
)
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import GraphSnapshotLimits, acquire_graph_snapshot
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.heartbeat_context import (
    HeartbeatContext,
    heartbeat_actions,
    heartbeat_context,
    require_heartbeat_lease,
)
from kora.engine.heartbeat_evidence import HeartbeatRecovery
from kora.engine.heartbeat_preparation import heartbeat_parent
from kora.engine.report_inputs import SummarySource, report_digest
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.engine.worker_history import HistoryAccessRejected
from kora.ir import ErrorClass
from kora.ir.agent_workspace import pinned_workspace
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.ir.node import ExecutionFailureReason
from kora.ir.personal_dag import MAX_ATTEMPTS
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.team_http_worker import (
    MAX_COMPLETE_REQUEST_BYTES,
    MAX_PATCH_BASE64_BYTES,
    MAX_SEAL_REQUEST_BYTES,
    MAX_WORKER_INPUTS_BYTES,
    PATCH_HEADER,
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WORKER_INPUTS_PATH,
    WorkerAgentBinding,
    WorkerAgentCompleteRequest,
    WorkerAgentCompleteResponse,
    WorkerAgentSealRequest,
    WorkerAgentSealResponse,
    WorkerAttemptTrace,
    WorkerCommandResult,
    WorkerInputs,
    WorkerInputsRequest,
    WorkerOutcome,
    WorkerPatch,
)
from kora.models.worker_claims import WorkerClaim, decoded_claim
from kora.observability import ProcessDiagnostics
from kora.protocols.activity import NoActivity
from kora.protocols.attempt_trace import TRACE_VERSION, AttemptTrace, TraceRefused
from kora.protocols.authentication import Authenticator, Principal
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.identity import GrantBinding
from kora.protocols.runtime import RuntimeCapabilities
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor, ClaimSystem
from kora.protocols.worker_heartbeats import WorkerHeartbeat


class WorkerAgentStore(Protocol):
    async def save_request(
        self, ctx: ProtocolContext, claim: WorkerClaim, request: bytes
    ) -> ClaimRequestDescriptor: ...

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
        """Validate and persist agent artifacts.

        Raise ValueError for invalid artifact content (mapped to
        ErrorClass.ARTIFACT_INVALID) or KoraProtocolError for storage failures
        (mapped to ErrorClass.INFRASTRUCTURE).
        """
        ...


class TeamRequestPreparer(Protocol):
    def __call__(self, claim: WorkerClaim, /) -> bytes: ...


@dataclass(frozen=True, slots=True, repr=False)
class LocalPreparation:
    inputs: WorkerInputs
    payload: bytes
    source: SummarySource | None


class LocalRecords(Protocol):
    async def save_change(
        self, ctx: ProtocolContext, claim: WorkerClaim, patch: WorkerPatch
    ) -> AgentArtifact: ...

    async def prepare(
        self,
        claim: WorkerClaim,
        descriptor: ClaimRequestDescriptor | None = None,
        *,
        seal_digest: str | None = None,
    ) -> LocalPreparation: ...

    async def save_command(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        command: WorkerCommandResult,
        prepared: LocalPreparation,
    ) -> tuple[AgentArtifact, AgentArtifact]: ...


class _DigestMismatch(ValueError):
    pass


class _AccountRefused(ValueError):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class _LoadedAttempt:
    claim: WorkerClaim
    descriptor: ClaimRequestDescriptor | None
    permitted: bool
    recovery: HeartbeatRecovery | None


def _runtime_selection(
    runtimes: Mapping[str, RuntimeCapabilities],
    selected: SelectedClaimNode,
    expected: str,
) -> ClaimRuntimeSelection:
    runtime, vcs = selected.context["runtime"], selected.context["vcs"]
    if runtime != expected or not isinstance(runtime, str) or not isinstance(vcs, str):
        raise ClaimSourcesRejected()
    capabilities = runtimes.get(runtime)
    if capabilities is None:
        raise ClaimSourcesRejected()
    return ClaimRuntimeSelection(runtime, vcs, capabilities.default_stall_after)


def _json_content_type(request: Request) -> bool:
    values = request.headers.getlist("content-type")
    return len(values) == 1 and values[0].split(";", 1)[0].strip().lower() == (
        "application/json"
    )


def _first_execution(current: HeartbeatContext, local_team: bool) -> bool:
    saved = current.attempt
    return (
        saved.status == "claimed"
        and 1 <= saved.number <= (MAX_ATTEMPTS if local_team else 1)
        and not saved.recovery_required
        and current.grant.mode == "execute"
    )


def _check_seal_eligible(
    current: HeartbeatContext, now: datetime, local_team: bool
) -> None:
    saved, grant = current.attempt, current.grant
    actions = heartbeat_actions(
        current,
        now,
        grant.closed_at is not None,
        saved.execution_state == "stopped",
        False,
    )
    if (
        "seal_request" not in actions
        or saved.current_dispatcher_open is not True
        or grant.evidence is not None
        or not _first_execution(current, local_team)
        or saved.grant_history_count != 1
    ):
        raise ClaimSourcesRejected()


def _check_complete_eligible(
    current: HeartbeatContext, now: datetime, local_team: bool
) -> None:
    saved, grant, node = current.attempt, current.grant, current.node
    history = current.history()
    if (
        grant.closed_at is None
        or grant.evidence is None
        or saved.execution_state != "stopped"
        or saved.current_dispatcher_open is not False
        or not _first_execution(current, local_team)
        or saved.desired_state != "run"
        or saved.cancel_cause is not None
        or history.count != 1
    ):
        raise ClaimSourcesRejected()
    verified = (
        saved.verified_history_epoch,
        saved.verified_history_count,
        saved.verified_history_digest,
    )
    if verified != (
        history.upper_epoch,
        history.count,
        history.digest,
    ):
        raise ClaimSourcesRejected()
    if (
        current.inherited_expiry
        or saved.deadline_expired_at is not None
        or (saved.deadline is not None and saved.deadline <= now)
        or node.status != "queued"
        or (not node.top_level and not local_team)
        or node.current_attempt_id != saved.id
        or current.run.status != "running"
    ):
        raise ClaimSourcesRejected()


def _protocol_context(
    claim: WorkerClaim,
    digest: str,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
) -> ProtocolContext:
    return ProtocolContext(
        claim.namespace_id,
        claim.run_id,
        claim.attempt_id,
        diagnostics.logger("api"),
        None,
        None,
        digest,
        None,
        clock,
        NoActivity(),
    )


async def _completion_body(
    request: Request, *, store_patches: bool
) -> tuple[WorkerAgentCompleteRequest, object | None]:
    limit = MAX_COMPLETE_REQUEST_BYTES + (
        MAX_PATCH_BASE64_BYTES if store_patches else 0
    )
    encoded = await read_bytes(request, limit)
    raw = decode_json_body(encoded)
    if not isinstance(raw, dict):
        raise BodyRejected(RequestRejection.FRAMEWORK_SHAPE)
    values = cast("dict[str, object]", raw)
    version = values.pop("attempt_trace_version", None)
    attachment = values.pop("attempt_trace", None)
    try:
        body = WorkerAgentCompleteRequest.model_validate(values)
    except ValidationError:
        raise BodyRejected(RequestRejection.FRAMEWORK_SHAPE) from None
    if len(encoded) > body.byte_limit:
        raise BodyRejected(RequestRejection.BYTE_LIMIT)
    return body, attachment if version == TRACE_VERSION else None


class WorkerAgentHttpRoute:
    """Stateless HTTP endpoints for team workers sealing and completing attempts."""

    def __init__(
        self,
        *,
        database: Database,
        authenticator: Authenticator,
        execution: AgentExecution,
        store: WorkerAgentStore,
        prepare_request: TeamRequestPreparer | None,
        local: LocalRecords | None = None,
        runtimes: Mapping[str, RuntimeCapabilities],
        limits: ClaimPollLimits,
        clock: Clock,
        diagnostics: ProcessDiagnostics,
    ) -> None:
        team = execution.team
        if team is None or team.namespace_id is None:
            raise ValueError("Team worker HTTP protocol requires a team execution.")
        self.database = database
        self.authenticator = authenticator
        self.execution = execution
        self.team: TeamExecution = team
        self.store = store
        if (local is not None) != team.local_team or (
            prepare_request is None
        ) != team.local_team:
            raise ValueError("A matching team request builder is required.")
        self.local = local
        self.prepare_request = prepare_request
        self.runtimes = dict(runtimes)
        self.limits = limits
        self.clock = clock
        self.diagnostics = diagnostics

    def register(self, framework: FastAPI) -> None:
        """Register the stateless worker agent seal and complete routes."""
        if self.local is not None:
            framework.add_api_route(
                WORKER_INPUTS_PATH,
                self.inputs,
                methods=["POST"],
                operation_id="worker_inputs",
                response_model=WorkerInputs,
            )
        framework.add_api_route(
            WORKER_AGENT_SEAL_PATH,
            self.seal,
            methods=["POST"],
            operation_id="worker_agent_seal",
            response_model=WorkerAgentSealResponse,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": WorkerAgentSealRequest.model_json_schema()
                        }
                    },
                }
            },
        )
        framework.add_api_route(
            WORKER_AGENT_COMPLETE_PATH,
            self.complete,
            methods=["POST"],
            operation_id="worker_agent_complete",
            response_model=WorkerAgentCompleteResponse,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": WorkerAgentCompleteRequest.model_json_schema()
                        }
                    },
                }
            },
        )

    async def _authenticate(self, request: Request) -> Principal | Response:
        existing = current_exchange().principal
        if existing is not None and existing.kind == "service":
            return existing
        result = await authenticate_route(
            request,
            self.authenticator,
            self.clock,
            "service",
            current_authority=True,
        )
        if isinstance(result, ApiErrorEnvelope):
            return error_response(result, method=request.method)
        return result

    async def _load_attempt(
        self,
        attempt_id: str,
        principal: Principal,
        binding: WorkerAgentBinding | WorkerInputsRequest,
        *,
        sealed: bool,
    ) -> _LoadedAttempt:
        if (
            principal.owner != binding.worker_id
            or principal.runtime != self.team.runtime
            or self.team.worker_id != binding.worker_id
            or self.team.incarnation_id != binding.incarnation_id
            or self.team.execution_domain_id != binding.execution_domain_id
        ):
            raise HistoryAccessRejected("forbidden")
        limits = self.limits
        deadline = asyncio.get_running_loop().time() + limits.read_seconds
        async with self.database.read_snapshot(deadline=deadline) as reader:
            if not await first_claim_basis_available(reader):
                raise ClaimSourcesRejected()
            parent = await heartbeat_parent(
                reader, attempt_id, principal, limits.history
            )
            body = WorkerHeartbeat(
                lease_epoch=binding.lease_epoch,
                dispatcher_id=binding.dispatcher_id,
            )
            current = await heartbeat_context(
                reader,
                attempt_id,
                body,
                principal,
                self.clock.now,
                limits.history,
                limits.worker_bytes,
            )
            if current.run.id != parent.id:
                raise HistoryAccessRejected("not_found")
            if (
                current.grant.worker_id != binding.worker_id
                or current.grant.id != binding.dispatcher_id
                or current.grant.lease_epoch != binding.lease_epoch
                or current.grant.incarnation_id != binding.incarnation_id
                or current.grant.execution_domain_id != binding.execution_domain_id
                or current.attempt.execution_domain_id != binding.execution_domain_id
            ):
                raise HistoryAccessRejected("stale")
            if (
                current.run.namespace_id != self.team.namespace_id
                or not await self.team.available_for(
                    reader, current.run.namespace_id, lock=False
                )
                or self.team.confirmed() is not True
            ):
                raise AgentExecutionRefused()
            if current.sealed != sealed:
                raise ClaimSourcesRejected()
            permitted = await GraphAccounts().permits_claim(
                reader,
                current.run.namespace_id,
                current.run.graph_id,
                current.run.id,
                team=True,
                lock=False,
            )
            if not sealed and not permitted:
                raise _AccountRefused()
            now = self.clock.now()
            if sealed:
                if not isinstance(binding, WorkerInputsRequest):
                    _check_complete_eligible(current, now, self.team.local_team)
            else:
                _check_seal_eligible(current, now, self.team.local_team)
            basis = await read_first_claim_basis(reader, binding.dispatcher_id)
            target = await claim_target(reader, attempt_id, limits.snapshot.sources)
            if basis is None or target is None:
                raise ClaimSourcesRejected()
            require_snapshot_time(deadline)
            source_binding = target.binding()
            sources = await acquire_claim_sources(
                reader, source_binding, limits.snapshot.sources
            )
            if sources is None or sources.revision != basis.source_revision + int(
                sealed
            ):
                raise ClaimSourcesRejected()
            scope = source_binding.run
            graph = await acquire_graph_snapshot(
                reader,
                GraphResourceScope(
                    scope.namespace_id, scope.graph_id, scope.version_id
                ),
                GraphSnapshotLimits(
                    limits.snapshot.graph,
                    limits.snapshot.graph_native_bytes,
                    limits.snapshot.owner_text_bytes,
                ),
            )
            params = await acquire_run_input_on_connection(
                reader, scope, RunInputField.PARAMS, limits.snapshot.inputs
            )
            if params is None:
                raise ClaimSourcesRejected()
            price = await acquire_claim_price(
                reader, scope.namespace_id, source_binding.price_table_id
            )
            decoded = decode_claim_sources(sources)
            if decoded.values["execution_policy"] is not None:
                policy: AcquiredClaimPolicy | None = None
            elif sealed:
                if self.team.runtime == "docker" or self.team.local_team:
                    raise ClaimSourcesRejected()
                policy = AcquiredClaimPolicy(revision=1, payload=b"{}")
            else:
                policy = await acquire_claim_policy(reader, scope.namespace_id)
            require_snapshot_time(deadline)
            acquired = AcquiredClaimSnapshot(
                graph.graph,
                graph.physical,
                graph.owners,
                params,
                sources,
                price,
                policy,
            )
            descriptor: ClaimRequestDescriptor | None = None
            if sealed:
                descriptor = ClaimRequestDescriptor.model_validate(
                    decoded.values["execution_request"]
                )
                if (
                    binding.request_digest is None
                    or descriptor.digest != "sha256:" + binding.request_digest
                ):
                    raise _DigestMismatch()
            require_heartbeat_lease(current.attempt, body, principal, self.clock.now())
            lease_until = current.attempt.lease_until
            if (
                lease_until is None
                or target.attempt.acknowledged_segment_offset is None
            ):
                raise ClaimSourcesRejected()
            pin = GraphVersionPin(
                target.run.graph_id,
                target.run.graph_version_id,
                acquired.graph.digests[1].decode(acquired.graph.encoding),
            )
            snapshot = prepare_claim_snapshot(
                acquired,
                pin,
                lambda selected: _runtime_selection(
                    self.runtimes, selected, target.attempt.runtime
                ),
                limits.snapshot,
                basis,
                team=self.team,
            )
            prepared = prepare_selected_claim(snapshot, None, target.attempt.deadline)
            if not isinstance(prepared.deadline, RecordedDeadlineBinding):
                raise ClaimSourcesRejected()
            history = current.history()
            grant = GrantBinding(
                dispatcher_id=current.grant.id,
                worker_id=current.grant.worker_id,
                incarnation_id=current.grant.incarnation_id,
                lease_epoch=current.grant.lease_epoch,
                execution_domain_id=current.grant.execution_domain_id,
                process=current.grant.process,
            )
            system = ClaimSystem(
                attempt_id=target.attempt.id,
                run_id=target.run.id,
                namespace_id=target.run.namespace_id,
                node_path=target.node.node_path,
                execution_domain_id=grant.execution_domain_id,
                dispatcher_id=grant.dispatcher_id,
                mode=current.grant.mode,
                lease_epoch=grant.lease_epoch,
                lease_until=lease_until,
                deadline=prepare_deadline_record(prepared.deadline.deadline),
                process=grant.process,
                current_grant=grant,
                grant_history=history,
                execution_request=None,
                handle=prepared.handle,
                acknowledged_segment_offset=target.attempt.acknowledged_segment_offset,
                permitted_actions=("seal_request",)
                if current.grant.mode == "execute" and history.count == 1
                else ("observe", "retire"),
            )
            encoded = ClaimDelivery(
                snapshot.material.immutable, snapshot.policy, system
            ).encode()
            claim = decoded_claim(ObjectReader(encoded.decode("utf-8")).object()).claim
            if claim is None:
                raise ClaimSourcesRejected()
            project = pinned_workspace(claim.resolved_config)
            if project is not None and self.local is not None:
                revision = await read_revision(
                    reader, claim.run_id, project.repo, project.rev
                )
                if revision is not None:
                    claim = claim.model_copy(update={"resolved_rev": revision})
            return _LoadedAttempt(
                claim, descriptor, permitted, current.attempt.recovery
            )

    def _refuse_access(self, error: HistoryAccessRejected, method: str) -> Response:
        codes = {
            "not_found": ApiErrorCode.NOT_FOUND,
            "forbidden": ApiErrorCode.FORBIDDEN,
            "stale": ApiErrorCode.STALE_GRANT,
            "conflict": ApiErrorCode.CONFLICT,
        }
        return error_response(
            definitive_error(
                codes[error.reason], request_id=current_exchange().request_id
            ),
            method=method,
        )

    def _conflict(self, method: str) -> Response:
        return error_response(
            definitive_error(
                ApiErrorCode.CONFLICT, request_id=current_exchange().request_id
            ),
            method=method,
        )

    async def inputs(self, attempt_id: str, request: Request) -> Response:
        principal = await self._authenticate(request)
        if isinstance(principal, Response):
            return principal
        if (
            self.local is None
            or not is_identifier(attempt_id)
            or request.scope.get("query_string")
            or not _json_content_type(request)
        ):
            return self._conflict(request.method)
        try:
            body = await read_json_body(
                request, WorkerInputsRequest, MAX_SEAL_REQUEST_BYTES
            )
            loaded = await self._load_attempt(
                attempt_id, principal, body, sealed=body.request_digest is not None
            )
            if not loaded.permitted:
                raise _AccountRefused()
            prepared = await self.local.prepare(loaded.claim, loaded.descriptor)
            if body.request_digest is not None:
                if sha256(prepared.payload).hexdigest() != body.request_digest:
                    raise _DigestMismatch()
                await self.execution.require_team_dispatch(
                    loaded.claim, principal, "sha256:" + body.request_digest
                )
            else:
                await self._load_attempt(attempt_id, principal, body, sealed=False)
            data = prepared.inputs.model_dump_json().encode()
            if len(data) > MAX_WORKER_INPUTS_BYTES:
                raise AgentExecutionRefused()
            return Response(
                data,
                media_type="application/json",
                headers={"Cache-Control": "no-store"},
            )
        except BodyRejected as rejected:
            return error_response(
                request_rejection(
                    rejected.reason, request_id=current_exchange().request_id
                ),
                method=request.method,
            )
        except HistoryAccessRejected as error:
            return self._refuse_access(error, request.method)
        except (
            ValueError,
            KoraProtocolError,
            UnsupportedTeamPolicy,
            AgentExecutionRefused,
            ClaimSourcesRejected,
        ):
            return self._conflict(request.method)
        except (DatabaseSnapshotRejected, SQLAlchemyError, *WRITER_ENTRY_NATIVE_ERRORS):
            return error_response(
                internal_error(request_id=current_exchange().request_id),
                method=request.method,
            )

    async def seal(self, attempt_id: str, request: Request) -> Response:
        """Seal an attempt's canonical request over HTTP for an authenticated worker."""
        exchange = current_exchange()
        principal = await self._authenticate(request)
        if isinstance(principal, Response):
            return principal
        if (
            not is_identifier(attempt_id)
            or request.scope.get("query_string")
            or not _json_content_type(request)
        ):
            return error_response(
                definitive_error(
                    ApiErrorCode.VALIDATION, request_id=exchange.request_id
                ),
                method=request.method,
            )
        try:
            body = await read_json_body(
                request, WorkerAgentSealRequest, MAX_SEAL_REQUEST_BYTES
            )
        except BodyRejected as rejected:
            return error_response(
                request_rejection(rejected.reason, request_id=exchange.request_id),
                method=request.method,
            )
        try:
            loaded = await self._load_attempt(attempt_id, principal, body, sealed=False)
            digest = "sha256:" + body.request_digest
            if body.resolved_rev is not None:
                if (
                    self.local is None
                    or pinned_workspace(loaded.claim.resolved_config) is None
                ):
                    raise AgentExecutionRefused()
                loaded = replace(
                    loaded,
                    claim=loaded.claim.model_copy(
                        update={"resolved_rev": body.resolved_rev}
                    ),
                )
            if self.local is not None:
                payload = (
                    await self.local.prepare(loaded.claim, seal_digest=digest)
                ).payload
            elif self.prepare_request is not None:
                payload = self.prepare_request(loaded.claim)
            else:
                raise AgentExecutionRefused()
            if sha256(payload).hexdigest() != body.request_digest:
                return self._conflict(request.method)
            if self.team.confirmed() is not True:
                raise AgentExecutionRefused()
            if body.resolved_rev is not None and self.local is not None:
                winner = await self.execution.propose_revision(
                    loaded.claim, principal, body.resolved_rev
                )
                if winner != body.resolved_rev:
                    loaded = replace(
                        loaded,
                        claim=loaded.claim.model_copy(update={"resolved_rev": winner}),
                    )
                    payload = (await self.local.prepare(loaded.claim)).payload
                    digest = "sha256:" + sha256(payload).hexdigest()
            context = _protocol_context(
                loaded.claim, digest, self.clock, self.diagnostics
            )
            descriptor = await self.store.save_request(context, loaded.claim, payload)
            if descriptor.digest != digest:
                return self._conflict(request.method)
            descriptor = await self.execution.seal(
                loaded.claim,
                principal,
                descriptor,
                trace_version=body.attempt_trace_version,
                supports_patches=request.headers.getlist(PATCH_HEADER) == ["1"],
            )
        except HistoryAccessRejected as error:
            return self._refuse_access(error, request.method)
        except (
            _AccountRefused,
            _DigestMismatch,
            AgentExecutionRefused,
            ClaimSourcesRejected,
            FirstAgentMismatch,
            UnsupportedTeamPolicy,
            KoraProtocolError,
            ValueError,
        ):
            return self._conflict(request.method)
        except (DatabaseSnapshotRejected, SQLAlchemyError, *WRITER_ENTRY_NATIVE_ERRORS):
            return error_response(
                internal_error(request_id=exchange.request_id), method=request.method
            )
        response = WorkerAgentSealResponse(
            accepted="seal",
            resolved_rev=loaded.claim.resolved_rev,
            patch_mode=descriptor.patch_mode,
            attempt_trace_version=descriptor.attempt_trace_version,
            attempt_id=attempt_id,
            request_digest=digest.removeprefix("sha256:"),
        )
        return JSONResponse(response.model_dump(mode="json"), status_code=200)

    async def complete(self, attempt_id: str, request: Request) -> Response:
        """Complete a sealed attempt from a bounded JSON result payload over HTTP."""
        exchange = current_exchange()
        principal = await self._authenticate(request)
        if isinstance(principal, Response):
            return principal
        if (
            not is_identifier(attempt_id)
            or request.scope.get("query_string")
            or not _json_content_type(request)
        ):
            return error_response(
                definitive_error(
                    ApiErrorCode.VALIDATION, request_id=exchange.request_id
                ),
                method=request.method,
            )
        try:
            body, attachment = await _completion_body(
                request, store_patches=self.team.store_patches
            )
        except BodyRejected as rejected:
            return error_response(
                request_rejection(rejected.reason, request_id=exchange.request_id),
                method=request.method,
            )
        try:
            loaded = await self._load_attempt(attempt_id, principal, body, sealed=True)
            descriptor = loaded.descriptor
            if descriptor is None:
                return self._conflict(request.method)
            digest = "sha256:" + body.request_digest
            prepared = None
            if self.local is not None and loaded.permitted and body.error_class is None:
                prepared = await self.local.prepare(loaded.claim, descriptor)
                if (
                    sha256(prepared.payload).hexdigest() != body.request_digest
                    or len(prepared.payload) != descriptor.storage_ref.total_size
                    or prepared.inputs.layout == "unavailable"
                ):
                    return self._conflict(request.method)
            if self.team.runtime == "docker" and self.prepare_request is not None:
                payload = self.prepare_request(loaded.claim)
                if (
                    sha256(payload).hexdigest() != body.request_digest
                    or descriptor.storage_ref.total_size != len(payload)
                ):
                    return self._conflict(request.method)
            artifacts: tuple[AgentArtifact, AgentArtifact] | None = None
            patch = None
            source: str | None = None
            error: ErrorClass | None = None
            diagnosis = None
            if not loaded.permitted:
                error = ErrorClass.INFRASTRUCTURE
            elif body.error_class is not None:
                if body.failure_reason and (
                    self.local is None
                    or pinned_workspace(loaded.claim.resolved_config) is None
                ):
                    raise AgentExecutionRefused()
                error = ErrorClass(body.error_class)
            elif body.command is not None:
                if (
                    self.local is None
                    or prepared is None
                    or loaded.claim.execution_context.kind != "command"
                    or self.team.confirmed() is not True
                ):
                    return self._conflict(request.method)
                context = _protocol_context(
                    loaded.claim, digest, self.clock, self.diagnostics
                )
                try:
                    artifacts = await self.local.save_command(
                        context, loaded.claim, body.command, prepared
                    )
                    source = report_digest(
                        digest, artifacts[0].digest, artifacts[1].digest
                    )
                except ValueError:
                    error = ErrorClass.ARTIFACT_INVALID
                except KoraProtocolError:
                    error = ErrorClass.INFRASTRUCTURE
            elif body.result is not None:
                if (
                    self.team.confirmed() is not True
                    or loaded.claim.execution_context.kind != "agent"
                ):
                    raise AgentExecutionRefused()
                if (
                    self.team.runtime == "docker"
                    and docker_session_image(
                        loaded.recovery,
                        attempt_id=attempt_id,
                        domain_id=body.execution_domain_id,
                        request_digest=digest,
                    )
                    != self.team.docker_image_digest
                ):
                    raise AgentExecutionRefused()
                patch = self.execution.prepare_patch(
                    loaded.claim, descriptor, body.patch
                )
                context = _protocol_context(
                    loaded.claim, digest, self.clock, self.diagnostics
                )
                try:
                    session = dict(body.result.session)
                    checked_session_metadata(
                        session,
                        harness=self.team.harness,
                        image_digest=self.team.docker_image_digest,
                        personal=self.team.local_team,
                    )
                    artifacts = await self.store.save(
                        context,
                        loaded.claim,
                        dict(body.result.summary),
                        session,
                        model=body.result.model,
                        source_binding_digest=body.result.source_binding_digest,
                    )
                    if loaded.claim.publishes_change:
                        if self.local is None or patch is None:
                            raise AgentExecutionRefused()
                        change = await self.local.save_change(
                            context, loaded.claim, patch.receipt
                        )
                        artifacts = (replace(artifacts[0], change=change), artifacts[1])
                    if prepared is not None and prepared.source is not None:
                        artifacts = (
                            replace(artifacts[0], draft_source=prepared.source),
                            artifacts[1],
                        )
                    source = body.result.source_binding_digest
                except ValueError as failure:
                    if isinstance(failure, ArtifactValidationError):
                        diagnosis = failure.diagnosis
                    artifacts = None
                    source = None
                    error = ErrorClass.ARTIFACT_INVALID
                except KoraProtocolError:
                    artifacts = None
                    source = None
                    error = ErrorClass.INFRASTRUCTURE
            else:
                return self._conflict(request.method)
            trace: AttemptTrace | None = None
            if (
                loaded.permitted
                and descriptor.attempt_trace_version == TRACE_VERSION
                and attachment is not None
            ):
                try:
                    if self.local is not None:
                        payload = (
                            prepared
                            or await self.local.prepare(loaded.claim, descriptor)
                        ).payload
                    elif self.prepare_request is not None:
                        payload = self.prepare_request(loaded.claim)
                    else:
                        raise TraceRefused()
                    if (
                        sha256(payload).hexdigest() == body.request_digest
                        and len(payload) == descriptor.storage_ref.total_size
                    ):
                        trace = WorkerAttemptTrace.model_validate(attachment).decode()
                except (FirstAgentMismatch, ValidationError, TraceRefused):
                    trace = None
            await self.execution.complete(
                loaded.claim,
                principal,
                descriptor,
                artifacts,
                source,
                error,
                reason=ExecutionFailureReason.WORKSPACE_UNAVAILABLE
                if loaded.permitted and body.failure_reason
                else None,
                diagnosis=diagnosis,
                trace=trace,
                patch=patch if error is None else None,
            )
            deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
            async with self.database.read_snapshot(deadline=deadline) as reader:
                committed = await read_attempt_status(reader, attempt_id)
            if committed not in ("succeeded", "failed"):
                return self._conflict(request.method)
            outcome: WorkerOutcome = (
                "succeeded" if committed == "succeeded" else "failed"
            )
        except (HistoryAccessRejected, AgentExecutionRefused) as rejected:
            if (
                isinstance(rejected, AgentExecutionRefused)
                or rejected.reason == "stale"
            ) and await self.execution.cancelled_completion(
                principal, attempt_id, body
            ):
                return error_response(
                    cancelled_grant_error(request_id=exchange.request_id),
                    method=request.method,
                )
            if isinstance(rejected, HistoryAccessRejected):
                return self._refuse_access(rejected, request.method)
            return self._conflict(request.method)
        except (
            _AccountRefused,
            _DigestMismatch,
            ClaimSourcesRejected,
            UnsupportedTeamPolicy,
            KoraProtocolError,
            ValueError,
        ):
            return self._conflict(request.method)
        except (DatabaseSnapshotRejected, SQLAlchemyError, *WRITER_ENTRY_NATIVE_ERRORS):
            return error_response(
                internal_error(request_id=exchange.request_id), method=request.method
            )
        response = WorkerAgentCompleteResponse(
            accepted="complete",
            attempt_id=attempt_id,
            request_digest=body.request_digest,
            outcome=outcome,
        )
        return JSONResponse(response.model_dump(mode="json"), status_code=200)


def create_worker_agent_application(
    route: WorkerAgentHttpRoute,
    request_id: Callable[[], str],
) -> ApiExchange:
    """Build a minimal ASGI app exposing only the stateless worker agent endpoints."""
    from kora.api.application import create_application

    return create_application(
        route.authenticator,
        route.diagnostics,
        route.clock,
        request_id,
        worker_agent=route,
    )
