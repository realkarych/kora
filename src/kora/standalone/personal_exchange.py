from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Literal

from starlette.responses import JSONResponse, Response

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.application import AgentTransition
from kora.api.errors import cancelled_grant_error, definitive_error
from kora.api.exchange import current_exchange
from kora.api.responses import error_response
from kora.api.run_result_route import RunResultUnavailable
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.client import KoraClient
from kora.engine.report_inputs import SummarySource, report_digest
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.ir import ErrorClass
from kora.ir.agent_workspace import PersonalHarness, repository_request
from kora.ir.command_result import CommandResultValidationError
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonShapeError
from kora.ir.node import ExecutionFailureReason
from kora.ir.personal_extensions import PublicationSpec
from kora.ir.structured_output import StructuredOutputValidationError
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.errors import ApiErrorCode
from kora.models.first_agent import (
    FirstAgentInstallation,
    NamedInputs,
    PersonalDraft,
    UnavailableDraft,
    prepare_personal_request,
    prepare_team_request,
)
from kora.models.team_http_worker import WorkerAgentBinding, WorkerPatch
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest, decoded_claim
from kora.observability import ComponentLogger
from kora.plugins.harness.codex.personal_result import PersonalResult
from kora.protocols.activity import NoActivity
from kora.protocols.attempt_trace import TRACE_VERSION, AttemptTrace
from kora.protocols.authentication import Principal
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone.agent_artifacts import AgentArtifactError
from kora.standalone.agent_records import AgentRecords, SelectionUnavailable
from kora.standalone.feedback_report import FeedbackInvalid
from kora.standalone.personal_diagnostics import log_artifact_issue, schema_issue
from kora.standalone.personal_harness import VERSIONS
from kora.standalone.personal_publication import PersonalPublications
from kora.standalone.personal_repositories import PersonalRepositories
from kora.standalone.report_result import ReportRequest, ReportResult, UnavailableReport


@dataclass(slots=True, repr=False)
class TurnDelivery:
    attempt_id: str
    request_digest: str
    outcome: PersonalResult | ReportResult | ErrorClass
    reason: ExecutionFailureReason | None = None
    diagnosis: ValidationDiagnosis | None = None
    trace: AttemptTrace | None = None


@dataclass(slots=True, repr=False)
class PersonalChannel:
    delivery: TurnDelivery | None = None
    patch: WorkerPatch | None = None
    selection_failure: ValidationDiagnosis | None = None
    report: ReportRequest | UnavailableReport | None = None
    draft: PersonalDraft | NamedInputs | UnavailableDraft | None = None
    claim: WorkerClaim | None = None
    descriptor: ClaimRequestDescriptor | None = None
    harness: PersonalHarness = "codex"
    repositories: PersonalRepositories = PersonalRepositories()
    publications: PersonalPublications | None = None

    @property
    def version(self) -> str:
        return VERSIONS[self.harness]

    def retire(self, claim: WorkerClaim) -> None:
        if (
            self.claim is None
            or self.claim.attempt_id != claim.attempt_id
            or self.claim.current_grant != claim.current_grant
            or self.claim.grant_history != claim.grant_history
        ):
            raise AgentExecutionRefused()
        self.selection_failure = None
        self.report = None
        self.draft = None
        self.delivery = None
        self.patch = None
        self.descriptor = None
        self.claim = None


class PersonalClient(KoraClient):
    async def transition(
        self, attempt: str, phase: Literal["seal", "complete"], payload: bytes
    ) -> None:
        response = await self._request_json(
            "POST",
            f"/api/v1/attempts/{attempt}/agent",
            lambda value: value,
            response_limit=4096,
            body={"phase": phase, "request_digest": sha256(payload).hexdigest()},
        )
        if response != {"accepted": phase}:
            raise AgentExecutionRefused()


class PersonalClaims(WorkerClaimsRoute):
    def __init__(
        self,
        poll: WorkerClaimPoll,
        execution: AgentExecution,
        records: AgentRecords,
        installation: FirstAgentInstallation,
        channel: PersonalChannel,
        principal: Principal,
        clock: Clock,
        log: ComponentLogger,
        *,
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(poll)
        if (
            poll.team is not execution.team
            or (None if poll.team is None else poll.team.namespace_id)
            != records.team_namespace
        ):
            raise AgentExecutionRefused()
        self.execution = execution
        self.records = records
        self.storage = records.storage
        self.installation = installation
        self.channel = channel
        self.principal = principal
        self.clock = clock
        self.log = log
        self._on_complete = on_complete

    def refuse(self) -> Response:
        return error_response(
            definitive_error(
                ApiErrorCode.CONFLICT, request_id=current_exchange().request_id
            ),
            method="POST",
        )

    async def __call__(self, worker_id: str, body: WorkerClaimRequest) -> Response:
        exchange = current_exchange()
        if (
            exchange.principal != self.principal
            or exchange.embedded_claim is None
            or self.channel.claim is not None
        ):
            return self.refuse()
        response = await super().__call__(worker_id, body)
        if response.status_code == 200:
            self.channel.claim = decoded_claim(
                ObjectReader(bytes(response.body).decode()).object()
            ).claim
            if (
                self.channel.claim is not None
                and self.execution.team is None
                and self.channel.claim.execution_context.kind == "command"
            ):
                try:
                    self.channel.report = await self.records.prepare_report(
                        self.channel.claim
                    )
                except RunResultUnavailable as failure:
                    if isinstance(failure, SelectionUnavailable):
                        self.channel.selection_failure = failure.diagnosis
                    self.channel.report = UnavailableReport(
                        self.channel.claim.attempt_id
                    )
            elif (
                self.channel.claim is not None
                and self.execution.team is None
                and self.channel.claim.execution_context.kind == "agent"
            ):
                repository = repository_request(self.channel.claim.resolved_config)
                if repository is not None and not any(
                    project.permits(repository)
                    for project in self.channel.repositories.projects
                ):
                    self.channel.draft = UnavailableDraft(self.channel.claim.attempt_id)
                    return response
                try:
                    self.channel.draft, _ = await self.records.prepare_draft(
                        self.channel.claim
                    )
                except RunResultUnavailable as failure:
                    if isinstance(failure, SelectionUnavailable):
                        self.channel.selection_failure = failure.diagnosis
                    self.channel.draft = UnavailableDraft(self.channel.claim.attempt_id)
        return response

    async def _verified_draft(
        self,
        context: ProtocolContext,
        claim: WorkerClaim,
        descriptor: ClaimRequestDescriptor,
    ) -> SummarySource:
        fresh, source = await self.records.prepare_draft(claim, descriptor)
        if fresh != self.channel.draft or source is None:
            raise RunResultUnavailable()
        request = prepare_personal_request(
            claim,
            self.installation,
            version=self.channel.version,
            harness=self.channel.harness,
            draft=fresh,
            projects=self.channel.repositories.projects,
        )
        try:
            stored = await self.storage.read_request(context, descriptor)
        except (AgentArtifactError, KoraProtocolError):
            raise RunResultUnavailable() from None
        if canonical_bytes(stored) != request.payload:
            raise RunResultUnavailable()
        return source

    async def transition(self, attempt: str, body: AgentTransition) -> Response:
        claim = self.channel.claim
        if (
            claim is None
            or claim.attempt_id != attempt
            or current_exchange().principal != self.principal
            or claim.current_grant.worker_id != self.principal.owner
        ):
            return self.refuse()
        digest = "sha256:" + body.request_digest
        context = ProtocolContext(
            claim.namespace_id,
            claim.run_id,
            claim.attempt_id,
            self.log,
            None,
            None,
            digest,
            None,
            self.clock,
            NoActivity(),
        )
        try:
            if body.phase == "seal":
                if self.execution.team is not None:
                    payload = prepare_team_request(
                        claim,
                        self.installation,
                        version=self.channel.version,
                        harness=self.channel.harness,
                    ).payload
                elif claim.execution_context.kind == "command":
                    if self.channel.report is None:
                        return self.refuse()
                    payload = self.channel.report.sealed(claim, self.installation)
                else:
                    payload = prepare_personal_request(
                        claim,
                        self.installation,
                        version=self.channel.version,
                        harness=self.channel.harness,
                        draft=self.channel.draft,
                        projects=self.channel.repositories.projects,
                    ).payload
                if (
                    self.channel.descriptor is not None
                    or sha256(payload).hexdigest() != body.request_digest
                ):
                    return self.refuse()
                descriptor = await self.storage.save_request(context, claim, payload)
                if descriptor.digest != digest:
                    return self.refuse()
                descriptor = await self.execution.seal(
                    claim,
                    self.principal,
                    descriptor,
                    supports_patches=self.execution.team is None,
                    trace_version=(
                        None
                        if repository_request(claim.resolved_config) is not None
                        else TRACE_VERSION
                    ),
                )
                self.channel.descriptor = descriptor
                if isinstance(self.channel.draft, PersonalDraft | NamedInputs):
                    try:
                        await self._verified_draft(context, claim, descriptor)
                    except RunResultUnavailable:
                        self.channel.draft = UnavailableDraft(attempt)
            else:
                delivery = self.channel.delivery
                if (
                    self.channel.descriptor is None
                    or self.channel.descriptor.digest != digest
                    or delivery is None
                    or delivery.attempt_id != attempt
                    or delivery.request_digest != digest
                ):
                    return self.refuse()
                outcome = delivery.outcome
                issue = None
                patch = None
                diagnosis = self.channel.selection_failure or delivery.diagnosis
                artifacts = None
                source = None
                error = None
                if isinstance(outcome, ErrorClass):
                    error = outcome
                elif isinstance(outcome, ReportResult):
                    if (
                        self.execution.team is not None
                        or not isinstance(self.channel.report, ReportRequest)
                        or claim.execution_context.kind != "command"
                    ):
                        return self.refuse()
                    try:
                        report, receipt = outcome.checked(self.channel.report)
                        artifacts = await self.storage.save_report(
                            context,
                            claim,
                            report,
                            receipt,
                            self.channel.report.revision,
                        )
                        if self.channel.report.source.bound is not None:
                            refreshed = await self.records.prepare_report(claim)
                            spec = refreshed.extension
                            if (
                                isinstance(spec, PublicationSpec)
                                and spec.mode == "dry_run"
                            ):
                                refreshed = replace(refreshed, resolved=report)
                            if refreshed != self.channel.report:
                                raise RunResultUnavailable()
                            artifacts = (
                                replace(artifacts[0], draft_source=refreshed.source),
                                artifacts[1],
                            )
                        source = report_digest(
                            digest, artifacts[0].digest, artifacts[1].digest
                        )
                    except (
                        AgentArtifactError,
                        FeedbackInvalid,
                        RunResultUnavailable,
                        JsonShapeError,
                        CommandResultValidationError,
                        StructuredOutputValidationError,
                    ) as failure:
                        if isinstance(failure, AgentArtifactError):
                            issue = schema_issue(failure.schema_rule)
                            diagnosis = failure.diagnosis
                        elif isinstance(failure, StructuredOutputValidationError):
                            diagnosis = failure.diagnosis
                        artifacts = None
                        error = ErrorClass.ARTIFACT_INVALID
                    except KoraProtocolError:
                        error = ErrorClass.INFRASTRUCTURE
                else:
                    try:
                        draft_source = None
                        if self.channel.draft is not None:
                            draft_source = await self._verified_draft(
                                context, claim, self.channel.descriptor
                            )
                        artifacts = await self.storage.save(
                            context,
                            claim,
                            outcome.summary,
                            outcome.session,
                            model=outcome.model,
                            source_binding_digest=outcome.source_binding_digest,
                        )
                        patch = self.execution.prepare_patch(
                            claim, self.channel.descriptor, self.channel.patch
                        )
                        if claim.publishes_change:
                            if patch is None:
                                raise AgentArtifactError()
                            change = await self.storage.save_change(
                                context, claim, patch.receipt
                            )
                            artifacts = (
                                replace(artifacts[0], change=change),
                                artifacts[1],
                            )
                        if draft_source is not None:
                            artifacts = (
                                replace(artifacts[0], draft_source=draft_source),
                                artifacts[1],
                            )
                        source = outcome.source_binding_digest
                    except (AgentArtifactError, RunResultUnavailable) as failure:
                        if isinstance(failure, AgentArtifactError):
                            issue = schema_issue(failure.schema_rule)
                            diagnosis = failure.diagnosis
                        artifacts = None
                        error = ErrorClass.ARTIFACT_INVALID
                    except KoraProtocolError:
                        error = ErrorClass.INFRASTRUCTURE
                try:
                    await self.execution.complete(
                        claim,
                        self.principal,
                        self.channel.descriptor,
                        artifacts,
                        source,
                        error,
                        patch=patch if error is None else None,
                        reason=delivery.reason,
                        diagnosis=diagnosis,
                        trace=delivery.trace,
                    )
                except AgentExecutionRefused:
                    grant = claim.current_grant
                    binding = WorkerAgentBinding(
                        worker_id=grant.worker_id,
                        incarnation_id=grant.incarnation_id,
                        execution_domain_id=grant.execution_domain_id,
                        dispatcher_id=grant.dispatcher_id,
                        lease_epoch=grant.lease_epoch,
                        request_digest=body.request_digest,
                    )
                    if not await self.execution.cancelled_completion(
                        self.principal, attempt, binding
                    ):
                        raise
                    return error_response(
                        cancelled_grant_error(request_id=current_exchange().request_id),
                        method="POST",
                    )
                if self.execution.team is None and issue is not None:
                    log_artifact_issue(claim, issue)
                self.channel.retire(claim)
                if self._on_complete is not None:
                    self._on_complete()
        except (
            AgentArtifactError,
            AgentExecutionRefused,
            FirstAgentMismatch,
            KoraProtocolError,
        ):
            return self.refuse()
        return JSONResponse({"accepted": body.phase})
