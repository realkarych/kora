import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, Protocol

from kora.api.agent_execution import AgentExecutionRefused
from kora.client.errors import ApiError, ClientError
from kora.db.completion import complete
from kora.ir import ErrorClass
from kora.ir.agent_workspace import LOCAL_FIELDS, HarnessOptions, PersonalHarness
from kora.ir.json import JsonObject
from kora.ir.node import ExecutionFailureReason
from kora.ir.personal_extensions import Discovery, Module, PublicationSpec, Signal
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.ir.vcs_ref import checked_projection
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import (
    FirstAgentInstallation,
    NamedInputs,
    PersonalDraft,
    PersonalRequest,
    UnavailableDraft,
    prepare_personal_request,
)
from kora.models.graphs import OpaqueObject
from kora.models.team_http_worker import WorkerPatch
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_usage import UsageReport
from kora.models.workers import WorkerRegistration
from kora.plugins.harness.claude.personal import run_claude_turn
from kora.plugins.harness.claude.personal_stream import ClaudeUsageSink
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
    TurnStage,
    run_personal_turn,
)
from kora.plugins.harness.codex.personal_result import (
    PersonalResult,
    PersonalResultError,
    PersonalUsageSink,
    prepare_agent_artifacts,
    prepare_personal_result,
)
from kora.plugins.harness.pi.personal import PiUsageSink, run_pi_turn
from kora.plugins.harness.trace_capture import observing
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.deadline_records import parsed_instant
from kora.protocols.harness import SessionResult
from kora.protocols.time import Clock
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.runner.filesystem import FilesystemError
from kora.standalone.personal_diagnostics import (
    ArtifactIssue,
    log_artifact_issue,
    log_claude_login_required,
    log_harness_failure,
    projection_issue,
)
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClient,
    TurnDelivery,
)
from kora.standalone.personal_steps import run_module
from kora.standalone.report_process import (
    CommandTimeout,
    ReportInvalid,
    ReportProcessError,
    run_report,
    run_trusted,
)
from kora.standalone.report_result import ReportRequest, ReportResult, UnavailableReport
from kora.standalone.trace_capture import capture_for
from kora.standalone.worker_cancellation import (
    cancelled_completion,
    cancelled_grant,
    report_closure,
    retire_refused_seal,
    retire_unstarted,
    watch_attempt,
    worker_lock_timeout,
)


class _Turn(Protocol):
    async def __call__(
        self,
        *,
        executable: Path,
        options: HarnessOptions,
        prompt: str,
        output_schema: JsonObject,
        sink: PersonalUsageSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure,
        worktree: AgentWorkspace | None,
        search_path: str,
    ) -> ChatGPTTurn | SessionResult: ...


@dataclass(frozen=True, slots=True)
class PersonalWorker:
    executable: Path
    registry: Path
    installation: FirstAgentInstallation
    registration: WorkerRegistration
    channel: PersonalChannel
    clock: Clock
    stop: asyncio.Event
    recovery: AsyncExitStack

    capacity: ClassVar[int] = 1
    turn = staticmethod(run_personal_turn)
    pi_turn = staticmethod(run_pi_turn)
    claude_turn = staticmethod(run_claude_turn)

    @classmethod
    def operation(cls, harness: PersonalHarness) -> _Turn:
        if harness == "claude":
            return cls.claude_turn
        return cls.pi_turn if harness == "pi" else cls.turn

    def _unstarted(self, closure: PersonalClosure) -> None:
        closure.not_started(self.clock.now())

    async def _agent_attempt(
        self,
        attempt: str,
        request: PersonalRequest,
        sink: PersonalUsageSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure,
    ) -> ChatGPTTurn | SessionResult:
        repo = None
        workspace = None
        if request.repository is not None:
            try:
                repo, workspace = await self.channel.repositories.prepare(
                    request.repository,
                    attempt,
                    stop=stop,
                    deadline=deadline,
                    change=request.change,
                    patch_sha256=request.patch_sha256,
                )
            except asyncio.CancelledError:
                await complete(asyncio.to_thread(self._unstarted, closure))
                raise
            except (OSError, WorktreeError):
                await complete(asyncio.to_thread(self._unstarted, closure))
                raise PersonalTurnError("workspace_unavailable") from None
        operation = self.operation(self.channel.harness)
        claim = self.channel.claim
        with TemporaryDirectory(prefix=f"kora-{attempt}-") as scratch:
            if claim is not None and LOCAL_FIELDS.intersection(claim.resolved_config):
                draft = self.channel.draft
                inputs: JsonObject = (
                    draft.values if isinstance(draft, NamedInputs) else claim.params
                )
                if "media_mode" in claim.resolved_config and not isinstance(
                    draft, NamedInputs
                ):
                    if isinstance(draft, PersonalDraft):
                        inputs = {"data": claim.params, "draft": draft.summary}
                    else:
                        inputs = {key: claim.params for key in claim.input_bindings}
                try:
                    workspace = await complete(
                        asyncio.to_thread(
                            self.channel.repositories.attachments,
                            dict(claim.resolved_config),
                            inputs,
                            workspace,
                            Path(scratch).resolve(),
                            prompt=request.prompt,
                        )
                    )
                    if workspace.video is not None and workspace.video.mode == "frames":
                        workspace = await self.channel.repositories.prepare_frames(
                            workspace, deadline=deadline, stop=stop
                        )
                except asyncio.CancelledError:
                    await complete(asyncio.to_thread(self._unstarted, closure))
                    raise
                except (ValueError, OSError, WorktreeError, RuntimeError):
                    await complete(asyncio.to_thread(self._unstarted, closure))
                    if "media_mode" in claim.resolved_config:
                        raise PersonalTurnError(
                            "media_unavailable", stage=TurnStage.MEDIA_INPUT
                        ) from None
                    raise PersonalTurnError("media_unavailable") from None
            video = workspace.video if workspace is not None else None
            prompt = request.prompt
            if video is not None and video.mode == "frames":
                prompt += "\n\n" + video.description
            turn = await operation(
                executable=self.executable,
                prompt=prompt,
                options=request.options,
                output_schema=request.schema,
                sink=sink,
                deadline=deadline,
                stop=stop,
                closure=closure,
                worktree=workspace,
                search_path=self.channel.repositories.search_path,
            )
        if isinstance(turn, SessionResult):
            success = turn.error_class is None and turn.output is not None
        else:
            success = (
                turn.result.failure_class is None and turn.result.output is not None
            )
        if success and video is not None and not video.delivered:
            raise PersonalTurnError(
                "media_not_delivered", stage=TurnStage.MEDIA_DELIVERY
            )
        if not success or repo is None or workspace is None:
            return turn
        if stop.is_set():
            raise PersonalTurnError("turn_stopped")
        try:
            claim = self.channel.claim
            descriptor = self.channel.descriptor
            if claim is None or descriptor is None or descriptor.patch_mode is None:
                raise WorktreeError()
            patch, change = await repo.save_change(
                workspace.root,
                deadline=deadline,
                stop=stop,
                publish=claim.publishes_change,
            )
            self.channel.patch = WorkerPatch.capture(
                attempt,
                repo.project.rev,
                patch,
                descriptor.patch_mode,
                change=None
                if change is None
                else OpaqueObject(checked_projection(change)),
            )
        except (OSError, WorktreeError, UnicodeError):
            if stop.is_set():
                raise PersonalTurnError("turn_stopped") from None
            raise PersonalResultError(ErrorClass.ARTIFACT_INVALID) from None
        return turn

    @asynccontextmanager
    async def _attempt_stop(
        self,
        client: PersonalClient,
        attempt: str,
        heartbeat: WorkerHeartbeat,
        *,
        lease_until: datetime | None = None,
    ) -> AsyncGenerator[asyncio.Event, None]:
        async with watch_attempt(
            self.stop, self.clock, client, attempt, heartbeat, lease_until=lease_until
        ) as stop:
            yield stop

    async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
        grant = claim.current_grant
        if (
            grant.worker_id != self.registration.name
            or grant.incarnation_id != self.registration.incarnation_id
            or grant.process != self.registration.process
            or grant.execution_domain_id != self.installation.execution_domain_id
            or grant.dispatcher_id != claim.dispatcher_id
            or grant.lease_epoch != claim.lease_epoch
        ):
            raise AgentExecutionRefused()
        request = None
        capture = None
        report = self.channel.report
        if claim.execution_context.kind == "command":
            if report is None:
                raise AgentExecutionRefused()
            payload = report.sealed(claim, self.installation)
        else:
            if report is not None:
                raise AgentExecutionRefused()
            request = prepare_personal_request(
                claim,
                self.installation,
                version=self.channel.version,
                harness=self.channel.harness,
                draft=self.channel.draft,
                projects=self.channel.repositories.projects,
            )
            payload = request.payload
        attempt = claim.attempt_id
        heartbeat = WorkerHeartbeat(
            lease_epoch=grant.lease_epoch, dispatcher_id=grant.dispatcher_id
        )
        try:
            await client.transition(attempt, "seal", payload)
        except ApiError as error:
            if not await retire_refused_seal(error, client, claim, self, self.clock):
                raise
            self.channel.retire(claim)
            return
        closure = PersonalClosure(
            registry=self.registry,
            grant=grant,
            history=claim.grant_history,
            attempt_id=attempt,
        )
        await complete(asyncio.to_thread(closure.reserve))
        try:
            lease = await client.heartbeat_attempt(attempt, heartbeat)
        except ApiError as error:
            if worker_lock_timeout(error):
                self.recovery.push_async_callback(
                    self._close_unstarted, client, claim, payload, closure, error
                )
            raise
        if await retire_unstarted(
            client, claim, lease, self, self.clock, reserved=closure
        ):
            self.channel.retire(claim)
            return
        if lease.desired_state != "run" or lease.mode != "execute":
            raise AgentExecutionRefused()
        digest = "sha256:" + sha256(payload).hexdigest()
        now = self.clock.now()
        budget = (
            900.0
            if request is not None
            else min(90.0, (lease.lease_until - now).total_seconds() - 15)
        )
        trusted = report.command if isinstance(report, ReportRequest) else None
        if trusted is not None:
            timeout = claim.resolved_config.get("timeout_seconds")
            if (
                type(timeout) is not int
                or not 1 <= timeout <= trusted.max_timeout_seconds
            ):
                raise AgentExecutionRefused()
            budget = float(timeout)
        stall = claim.limits.get("stall_after_us")
        if trusted is None and isinstance(stall, str) and stall.isdecimal():
            budget = min(budget, int(stall) / 1_000_000)
        if claim.deadline.value is not None:
            deadline = claim.deadline.value
            budget = min(
                budget,
                (parsed_instant(deadline.at) - now).total_seconds()
                - int(deadline.clock_uncertainty_us) / 1_000_000,
            )
        started = self.clock.monotonic_ns()
        outcome: PersonalResult | ReportResult | ErrorClass
        sink = None
        reason = None
        diagnosis = None
        stage = None
        codex_refusal = None
        if isinstance(self.channel.draft, UnavailableDraft):
            await complete(asyncio.to_thread(self._unstarted, closure))
            outcome = ErrorClass.HARNESS_ERROR
        elif isinstance(report, UnavailableReport):
            await complete(asyncio.to_thread(self._unstarted, closure))
            outcome = ErrorClass.ARTIFACT_INVALID
        elif report is not None:
            try:
                async with self._attempt_stop(
                    client, attempt, heartbeat, lease_until=lease.lease_until
                ) as attempt_stop:
                    extension = report.extension
                    cutoff = asyncio.get_running_loop().time() + budget
                    duration = None
                    if report.command is not None:
                        raw, duration = await run_trusted(
                            claim,
                            report.command,
                            report.summaries,
                            self.channel.repositories,
                            cutoff,
                            attempt_stop,
                            closure,
                        )
                    elif isinstance(extension, Discovery):
                        try:
                            inputs = report.source.resolve(report.summaries)
                            snapshot = await complete(
                                asyncio.to_thread(
                                    self.channel.repositories.discover,
                                    inputs.get("items"),
                                    extension.extensions,
                                )
                            )
                        except (OSError, ValueError, RuntimeError, WorktreeError):
                            await complete(asyncio.to_thread(self._unstarted, closure))
                            raise ReportProcessError() from None
                        raw = await run_report(
                            payload=canonical_bytes(snapshot),
                            module_source=(
                                b"import sys\nsys.stdout.write(sys.stdin.read())"
                            ),
                            builtin=True,
                            deadline=cutoff,
                            stop=attempt_stop,
                            closure=closure,
                        )
                    elif isinstance(extension, PublicationSpec):
                        publications = self.channel.publications
                        if publications is None:
                            raise ReportProcessError()
                        try:
                            async with asyncio.timeout_at(cutoff):
                                resolved = await publications.execute(
                                    claim, report, extension, attempt_stop, cutoff
                                )
                        except TimeoutError:
                            await complete(asyncio.to_thread(self._unstarted, closure))
                            raise CommandTimeout() from None
                        self.channel.report = replace(report, resolved=resolved)
                        raw = await run_report(
                            payload=canonical_bytes(resolved),
                            module_source=(
                                b"import sys\nsys.stdout.write(sys.stdin.read())"
                            ),
                            builtin=True,
                            deadline=cutoff,
                            stop=attempt_stop,
                            closure=closure,
                        )
                    elif isinstance(extension, Module):
                        raw = await run_module(
                            self.registry.parent.parent,
                            claim,
                            extension,
                            report.source.resolve(report.summaries),
                            cutoff,
                            attempt_stop,
                            closure,
                        )
                    elif isinstance(extension, Signal) and report.resolved is None:
                        raise ReportProcessError()
                    else:
                        raw = await run_report(
                            payload=report.stdin(),
                            module_source=(
                                b"import sys\nsys.stdout.write(sys.stdin.read())"
                                if report.resolved is not None
                                else None
                            ),
                            builtin=report.builtin,
                            deadline=cutoff,
                            stop=attempt_stop,
                            closure=closure,
                        )
                outcome = ReportResult(
                    raw,
                    duration
                    if duration is not None
                    else (self.clock.monotonic_ns() - started) // 1_000_000,
                )
            except (ApiError, ClientError):
                outcome = ErrorClass.INFRASTRUCTURE
            except CommandTimeout:
                outcome = ErrorClass.TIMEOUT
            except ReportInvalid as invalid:
                if (
                    report.builtin
                    and report.command is None
                    and report.extension is None
                    and invalid.execution_reason is None
                ):
                    issue = projection_issue(report.document())
                    if issue is not None:
                        log_artifact_issue(claim, issue)
                        diagnosis = ValidationDiagnosis(
                            stage="projection",
                            rule="expected_one_active_input"
                            if issue is ArtifactIssue.COALESCE
                            else "missing_input",
                        )
                outcome = ErrorClass.ARTIFACT_INVALID
                reason = invalid.execution_reason
            except ReportProcessError as failure:
                if closure.awaiting_launch:
                    await complete(asyncio.to_thread(self._unstarted, closure))
                outcome = (
                    ErrorClass.ARTIFACT_INVALID
                    if failure.execution_reason
                    == ExecutionFailureReason.WORKSPACE_UNAVAILABLE
                    else ErrorClass.COMMAND_FAILED
                )
                reason = (
                    ExecutionFailureReason.WORKER_SHUTDOWN
                    if self.stop.is_set()
                    else failure.execution_reason
                )
        elif request is not None:
            descriptor = self.channel.descriptor
            capture = capture_for(
                descriptor.attempt_trace_version if descriptor else None,
                self.channel.harness,
                team=False,
            )
            harness = self.channel.harness
            sink = {
                "pi": PiUsageSink,
                "claude": ClaudeUsageSink,
                "codex": PersonalUsageSink,
            }[harness]()
            try:
                async with self._attempt_stop(
                    client,
                    attempt,
                    heartbeat,
                    lease_until=lease.lease_until,
                ) as attempt_stop:
                    cutoff = asyncio.get_running_loop().time() + budget
                    with observing(capture):
                        turn = await self._agent_attempt(
                            attempt, request, sink, cutoff, attempt_stop, closure
                        )
                disabled = (
                    sink.tools_disabled
                    if isinstance(turn, SessionResult)
                    else turn.tools_disabled
                )
                if disabled != (request.options.tools is False):
                    raise PersonalResultError()
                if isinstance(turn, SessionResult):
                    model = turn.usage[0].model if turn.usage else sink.model
                    if model is None:
                        raise PersonalResultError()
                    if (
                        harness == "codex"
                        or turn.harness != harness
                        or turn.installed_version != self.channel.version
                        or turn.billing_class != "subscription"
                        or turn.usage != sink.ledger.rows()
                        or turn.usage_coverage != sink.ledger.coverage(result_seen=True)
                        or any(
                            row.model != model
                            or row.billing_class != "subscription"
                            or (harness == "pi" and row.reported_usd is not None)
                            for row in turn.usage
                        )
                    ):
                        raise PersonalResultError()
                    outcome = prepare_agent_artifacts(
                        turn,
                        model=model,
                        attempt_id=attempt,
                        node_path=claim.node_path,
                        worker_id=grant.worker_id,
                        price=claim.price_table,
                        duration_ms=(self.clock.monotonic_ns() - started) // 1_000_000,
                        request_digest=digest,
                        tools_disabled=disabled,
                    )
                else:
                    if harness != "codex":
                        raise PersonalResultError()
                    if (
                        self.stop.is_set()
                        and turn.result.data.subtype == "codex_interrupted"
                    ):
                        reason = ExecutionFailureReason.WORKER_SHUTDOWN
                    outcome = prepare_personal_result(
                        turn,
                        sink.ledger,
                        attempt_id=attempt,
                        node_path=claim.node_path,
                        worker_id=grant.worker_id,
                        price=claim.price_table,
                        duration_ms=(self.clock.monotonic_ns() - started) // 1_000_000,
                        request_digest=digest,
                    )
            except (ApiError, ClientError):
                outcome = ErrorClass.INFRASTRUCTURE
            except PersonalTurnError as failure:
                outcome = ErrorClass.HARNESS_ERROR
                if self.stop.is_set():
                    reason = ExecutionFailureReason.WORKER_SHUTDOWN
                elif failure.stage in (
                    TurnStage.MEDIA_INPUT,
                    TurnStage.MEDIA_PROVIDER,
                    TurnStage.MEDIA_DELIVERY,
                ):
                    stage = failure.stage
                    if stage == TurnStage.MEDIA_PROVIDER:
                        codex_refusal = failure.codex_refusal
                        outcome = ErrorClass.CONFIG_ERROR
                elif harness == "claude" and failure.args in (
                    ("claude_authentication_failed",),
                    ("claude_login_required",),
                ):
                    if failure.args == ("claude_authentication_failed",):
                        outcome = ErrorClass.CONFIG_ERROR
                    log_claude_login_required(claim)
                elif failure.args == ("workspace_unavailable",):
                    outcome = ErrorClass.HARNESS_ERROR
                    reason = ExecutionFailureReason.WORKSPACE_UNAVAILABLE
                elif failure.args == ("server_failed",):
                    reason = ExecutionFailureReason.NONZERO_EXIT
                elif harness in ("codex", "pi") and failure.args not in (
                    ("turn_stopped",),
                    ("turn_stop_before_start",),
                ):
                    stage = failure.stage
                    if harness == "codex":
                        codex_refusal = failure.codex_refusal
            except PersonalResultError as failure:
                outcome = failure.error_class
                diagnosis = failure.diagnosis
        else:
            raise AgentExecutionRefused()
        delivery = TurnDelivery(
            attempt,
            digest,
            outcome,
            reason,
            diagnosis,
            capture.finish() if capture else None,
        )
        await self._finish(
            client, claim, payload, closure, delivery, sink, stage, codex_refusal
        )

    async def _close_unstarted(
        self,
        client: PersonalClient,
        claim: WorkerClaim,
        payload: bytes,
        closure: PersonalClosure,
        refusal: ApiError,
    ) -> None:
        agent = claim.execution_context.kind == "agent"
        delivery = TurnDelivery(
            claim.attempt_id,
            "sha256:" + sha256(payload).hexdigest(),
            ErrorClass.HARNESS_ERROR if agent else ErrorClass.COMMAND_FAILED,
        )
        try:
            await complete(asyncio.to_thread(self._unstarted, closure))
            await self._finish(
                client,
                claim,
                payload,
                closure,
                delivery,
                PersonalUsageSink() if agent else None,
            )
        except (
            AgentExecutionRefused,
            ApiError,
            ClientError,
            FilesystemError,
            OSError,
        ) as failure:
            raise refusal from failure

    async def _finish(
        self,
        client: PersonalClient,
        claim: WorkerClaim,
        payload: bytes,
        closure: PersonalClosure,
        delivery: TurnDelivery,
        sink: PersonalUsageSink | None,
        stage: TurnStage | None = None,
        codex_refusal: ChatGPTFailure | None = None,
    ) -> None:
        attempt = claim.attempt_id
        grant = claim.current_grant
        usage = None
        if sink is not None:
            outcome = delivery.outcome
            if isinstance(outcome, PersonalResult):
                rows, coverage = outcome.usage, outcome.usage_coverage
            else:
                rows = sink.ledger.rows()
                coverage = sink.ledger.coverage(result_seen=False)
            usage = UsageReport(
                lease_epoch=grant.lease_epoch,
                dispatcher_id=grant.dispatcher_id,
                rows=rows,
                coverage=coverage,
            )
        closed = await report_closure(client, claim, closure.evidence, usage=usage)
        if cancelled_grant(claim, closed):
            self.channel.retire(claim)
            return
        if (
            closed.desired_state != "run"
            or closed.grant_history_verified != claim.grant_history
            or "report_result" not in closed.permitted_actions
        ):
            raise AgentExecutionRefused()
        self.channel.delivery = delivery
        try:
            await client.transition(attempt, "complete", payload)
        except ApiError as error:
            if not cancelled_completion(error):
                raise
            self.channel.retire(claim)
        else:
            if stage is not None:
                log_harness_failure(claim, stage, codex_refusal)
        finally:
            self.channel.delivery = None
