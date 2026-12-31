from dataclasses import dataclass, replace
from hashlib import sha256

from kora.api.run_result_route import RunResultUnavailable
from kora.api.worker_agent_http import LocalPreparation
from kora.engine.agent_records import AgentArtifact
from kora.engine.report_inputs import SummarySource
from kora.ir.agent_workspace import (
    HARNESS_FIELDS,
    RepositoryGrant,
    authorize_command,
    trusted_command,
)
from kora.ir.command_result import CommandResultValidationError
from kora.ir.feedback import feedback_config
from kora.ir.json import JsonShapeError
from kora.ir.personal_dag import builtin_operation
from kora.ir.structured_output import StructuredOutputValidationError
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.models.first_agent import (
    MAX_CHAIN_INPUT_BYTES,
    FirstAgentInstallation,
    NamedInputs,
    PersonalDraft,
    PersonalRequest,
    UnavailableDraft,
    check_personal_grant,
    prepare_personal_request,
    workspace_change,
)
from kora.models.team_http_worker import WorkerCommandResult, WorkerInputs, WorkerPatch
from kora.models.worker_claims import WorkerClaim
from kora.protocols.common import ProtocolContext
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone.agent_records import AgentRecords
from kora.standalone.feedback_report import FeedbackInvalid
from kora.standalone.report_process import LEGACY_FEEDBACK_REVISION, report_revision
from kora.standalone.report_result import ReportRequest, ReportResult, UnavailableReport
from kora.standalone.team_harness import TEAM_HARNESS_VERSIONS, TeamHarness


@dataclass(frozen=True, slots=True, repr=False)
class LocalRequest:
    payload: bytes
    agent: PersonalRequest | None = None
    stdin: bytes | None = None
    builtin: bool = False
    command: ReportRequest | None = None


def local_request(
    claim: WorkerClaim,
    inputs: WorkerInputs,
    harness: TeamHarness,
    projects: tuple[RepositoryGrant, ...],
) -> LocalRequest:
    if inputs.attempt_id != claim.attempt_id:
        raise FirstAgentMismatch()
    installation = inputs.installation
    layout = inputs.layout
    unavailable = layout == "unavailable"
    if claim.execution_context.kind == "command":
        if unavailable:
            return LocalRequest(
                UnavailableReport(claim.attempt_id).sealed(claim, installation)
            )
        check_personal_grant(claim, installation, "command")
        config = dict(claim.resolved_config)
        builtin = config != feedback_config()
        if builtin and not trusted_command(config):
            builtin_operation(config)
        if (
            layout not in ("command", "feedback")
            or (builtin and layout != "command")
            or claim.execution_policy.get("values")
            != {"namespace": {}, "node": {"tool_policy": {}}}
            or claim.execution_policy.get("semantics")
            != claim.execution_context.execution_semantics
        ):
            raise FirstAgentMismatch()
        source = SummarySource(
            claim.run_id,
            claim.execution_context.graph_version_id,
            claim.node_path,
            inputs.references,
            dict(claim.params),
            dict(claim.input_bindings) if layout == "command" else None,
            config if layout == "command" else None,
        )
        if trusted_command(config):
            try:
                profile = authorize_command(config, projects, team=True)
                summaries = decode_strict_json(inputs.data.encode(), 1024**2, 32)
                if not isinstance(summaries, dict) or not all(
                    isinstance(value, dict) for value in summaries.values()
                ):
                    raise FirstAgentMismatch()
                _, patch_sha256 = workspace_change(config, summaries)
                report = ReportRequest(
                    replace(
                        source,
                        resolved_rev=claim.resolved_rev,
                        patch_sha256=patch_sha256,
                    ),
                    {
                        name: value
                        for name, value in summaries.items()
                        if isinstance(value, dict)
                    },
                    command=profile,
                )
                return LocalRequest(report.sealed(claim, installation), command=report)
            except ValueError:
                raise FirstAgentMismatch() from None
        if source.bindings() != claim.input_bindings:
            raise FirstAgentMismatch()
        payload = source.report_request(
            claim.attempt_id, report_revision(builtin=builtin)
        )
        return LocalRequest(payload, stdin=inputs.data.encode(), builtin=builtin)
    draft: NamedInputs | PersonalDraft | UnavailableDraft | None = None
    if unavailable:
        draft = UnavailableDraft(claim.attempt_id)
    elif layout != "literal":
        data = decode_strict_json(inputs.data.encode(), MAX_CHAIN_INPUT_BYTES, 32)
        if not isinstance(data, dict):
            raise FirstAgentMismatch()
        source = SummarySource(
            claim.run_id,
            claim.execution_context.graph_version_id,
            claim.node_path,
            inputs.references,
            dict(claim.params),
            dict(claim.input_bindings),
        )
        if layout == "named":
            draft = NamedInputs(
                source.run_id,
                source.graph_version_id,
                source.node_path,
                source.params,
                source.bindings(),
                source.descriptors(),
                data,
            )
        elif layout == "draft" and len(inputs.references) == 1:
            draft = PersonalDraft(
                source.run_id,
                source.graph_version_id,
                source.node_path,
                source.params,
                inputs.references[0],
                data,
            )
        else:
            raise FirstAgentMismatch()
    if claim.resolved_config.keys() & HARNESS_FIELDS:
        raise FirstAgentMismatch()
    agent = prepare_personal_request(
        claim,
        installation,
        harness=harness,
        version=TEAM_HARNESS_VERSIONS[harness],
        projects=projects,
        draft=draft,
    )
    return LocalRequest(agent.payload, agent=None if unavailable else agent)


@dataclass(frozen=True, slots=True)
class LocalTeamRecords:
    records: AgentRecords
    installation: FirstAgentInstallation
    harness: TeamHarness
    projects: tuple[RepositoryGrant, ...]

    async def save_change(
        self, ctx: ProtocolContext, claim: WorkerClaim, patch: WorkerPatch
    ) -> AgentArtifact:
        return await self.records.storage.save_change(ctx, claim, patch)

    def _sealed_report(
        self, claim: WorkerClaim, request: ReportRequest, digest: str | None
    ) -> tuple[bytes, str]:
        current = request.sealed(claim, self.installation)
        if digest is None or digest == "sha256:" + sha256(current).hexdigest():
            return current, request.revision
        if request.supports_legacy_report:
            previous = request.source.report_request(
                claim.attempt_id, LEGACY_FEEDBACK_REVISION
            )
            if digest == "sha256:" + sha256(previous).hexdigest():
                return previous, LEGACY_FEEDBACK_REVISION
        raise FirstAgentMismatch()

    async def prepare(
        self,
        claim: WorkerClaim,
        descriptor: ClaimRequestDescriptor | None = None,
        *,
        seal_digest: str | None = None,
    ) -> LocalPreparation:
        source = None
        inputs = WorkerInputs(
            attempt_id=claim.attempt_id,
            installation=self.installation,
            layout="literal",
            references=(),
            data="",
        )
        try:
            if claim.execution_context.kind == "command":
                report = await self.records.prepare_report(claim)
                source = report.source
                data = (
                    canonical_bytes(dict(report.summaries))
                    if report.command is not None
                    else report.stdin()
                )
                if len(data) > 1024**2:
                    raise RunResultUnavailable()
                inputs = WorkerInputs(
                    attempt_id=claim.attempt_id,
                    installation=self.installation,
                    layout="command" if source.bound is not None else "feedback",
                    references=source.inputs,
                    data=data.decode(),
                )
                payload, _ = self._sealed_report(
                    claim, report, descriptor.digest if descriptor else seal_digest
                )
                return LocalPreparation(inputs, payload, source)
            draft, source = await self.records.prepare_draft(claim, descriptor)
            if draft is not None:
                if source is None:
                    raise FirstAgentMismatch()
                inputs = WorkerInputs(
                    attempt_id=claim.attempt_id,
                    installation=self.installation,
                    layout="named" if isinstance(draft, NamedInputs) else "draft",
                    references=source.inputs,
                    data=canonical_bytes(
                        draft.values
                        if isinstance(draft, NamedInputs)
                        else draft.summary
                    ).decode(),
                )
        except RunResultUnavailable:
            source = None
            inputs = WorkerInputs(
                attempt_id=claim.attempt_id,
                installation=self.installation,
                layout="unavailable",
                references=(),
                data="",
            )
        request = local_request(claim, inputs, self.harness, self.projects)
        return LocalPreparation(inputs, request.payload, source)

    async def save_command(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        command: WorkerCommandResult,
        prepared: LocalPreparation,
    ) -> tuple[AgentArtifact, AgentArtifact]:
        try:
            request = await self.records.prepare_report(claim)
            if ctx.request_digest is None:
                raise FirstAgentMismatch()
            payload, revision = self._sealed_report(claim, request, ctx.request_digest)
            if payload != prepared.payload or request.source != prepared.source:
                raise FirstAgentMismatch()
            result = ReportResult(command.output.encode(), command.duration_ms)
            report, receipt = result.checked(request, revision=revision)
            artifacts = await self.records.storage.save_report(
                ctx, claim, report, receipt, revision
            )
            return replace(artifacts[0], draft_source=request.source), artifacts[1]
        except (
            RunResultUnavailable,
            FeedbackInvalid,
            JsonShapeError,
            CommandResultValidationError,
            StructuredOutputValidationError,
        ):
            raise FirstAgentMismatch() from None
