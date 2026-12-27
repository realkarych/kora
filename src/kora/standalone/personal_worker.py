import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import ClassVar, Protocol

from kora.api.agent_execution import AgentExecutionRefused
from kora.client.errors import ApiError, ClientError
from kora.db.completion import complete
from kora.ir import ErrorClass
from kora.ir.agent_workspace import PersonalHarness
from kora.ir.json import JsonObject
from kora.ir.node import ExecutionFailureReason
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.models.errors import ApiErrorCode
from kora.models.first_agent import (
    FirstAgentInstallation,
    PersonalRequest,
    UnavailableDraft,
    prepare_personal_request,
)
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_usage import UsageReport
from kora.models.workers import WorkerRegistration
from kora.plugins.harness.claude.personal import run_claude_turn
from kora.plugins.harness.claude.personal_stream import MODEL as CLAUDE_MODEL
from kora.plugins.harness.claude.personal_stream import ClaudeUsageSink
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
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
from kora.plugins.harness.pi.personal_stream import MODEL as PI_MODEL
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
    projection_issue,
)
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClient,
    TurnDelivery,
)
from kora.standalone.report_process import ReportInvalid, ReportProcessError, run_report
from kora.standalone.report_result import ReportResult, UnavailableReport
from kora.standalone.trace_capture import capture_for
from kora.standalone.worker_cancellation import (
    cancelled_completion,
    cancelled_grant,
    report_closure,
    retire_refused_seal,
    retire_unstarted,
    worker_lock_timeout,
)


class _Turn(Protocol):
    async def __call__(
        self,
        *,
        executable: Path,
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
        closure.reserve()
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
                    request.repository, attempt, stop=stop, deadline=deadline
                )
            except asyncio.CancelledError:
                await complete(asyncio.to_thread(self._unstarted, closure))
                raise
            except (OSError, WorktreeError):
                await complete(asyncio.to_thread(self._unstarted, closure))
                raise PersonalTurnError("workspace_unavailable") from None
        operation = self.operation(self.channel.harness)
        turn = await operation(
            executable=self.executable,
            prompt=request.prompt,
            output_schema=request.schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
            worktree=workspace,
            search_path=self.channel.repositories.search_path,
        )
        if repo is None or workspace is None:
            return turn
        if isinstance(turn, SessionResult):
            success = turn.error_class is None and turn.output is not None
        else:
            success = (
                turn.result.failure_class is None and turn.result.output is not None
            )
        if not success:
            return turn
        if stop.is_set():
            raise PersonalTurnError("turn_stopped")
        try:
            await repo.save_patch(workspace.root, deadline=deadline, stop=stop)
        except (OSError, WorktreeError):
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
        stop = asyncio.Event()
        timer: asyncio.TimerHandle | None = None

        def renew(until: datetime) -> None:
            nonlocal timer
            if timer is not None:
                timer.cancel()
            remaining = (until - self.clock.now()).total_seconds() - 15
            if remaining <= 0:
                stop.set()
            else:
                timer = asyncio.get_running_loop().call_later(remaining, stop.set)

        if lease_until is not None:
            renew(lease_until)
        if self.stop.is_set():
            stop.set()

        async def shutdown() -> None:
            await self.stop.wait()
            stop.set()

        async def monitor() -> None:
            try:
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=1)
                        return
                    except TimeoutError:
                        pass
                    if stop.is_set():
                        return
                    try:
                        lease = await client.heartbeat_attempt(attempt, heartbeat)
                    except ApiError as error:
                        if (
                            error.code == ApiErrorCode.STALE_GRANT
                            or cancelled_completion(error)
                        ):
                            return
                        detail = error.body.get("error")
                        if isinstance(detail, dict) and detail.get("retryable") is True:
                            continue
                        raise
                    if lease.desired_state != "run" or lease.mode != "execute":
                        return
                    if lease_until is not None:
                        renew(lease.lease_until)
            finally:
                if active:
                    stop.set()

        active = True
        stop_watcher = asyncio.create_task(shutdown())
        lease_watcher = asyncio.create_task(monitor())
        try:
            yield stop
        finally:
            active = False
            stop.set()
            if timer is not None:
                timer.cancel()
            stop_watcher.cancel()
            await complete(
                asyncio.gather(stop_watcher, lease_watcher, return_exceptions=True)
            )
        if not lease_watcher.cancelled():
            lease_watcher.result()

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
        try:
            lease = await client.heartbeat_attempt(attempt, heartbeat)
        except ApiError as error:
            if worker_lock_timeout(error):
                self.recovery.push_async_callback(
                    self._close_unstarted, client, claim, payload, closure, error
                )
            raise
        if await retire_unstarted(client, claim, lease, self, self.clock):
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
        stall = claim.limits.get("stall_after_us")
        if isinstance(stall, str) and stall.isdecimal():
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
        if isinstance(self.channel.draft, UnavailableDraft):
            await complete(asyncio.to_thread(self._unstarted, closure))
            outcome = ErrorClass.HARNESS_ERROR
        elif isinstance(report, UnavailableReport):
            await complete(asyncio.to_thread(self._unstarted, closure))
            outcome = ErrorClass.ARTIFACT_INVALID
        elif report is not None:
            try:
                async with self._attempt_stop(
                    client, attempt, heartbeat
                ) as attempt_stop:
                    raw = await run_report(
                        payload=report.stdin(),
                        builtin=report.builtin,
                        deadline=asyncio.get_running_loop().time() + budget,
                        stop=attempt_stop,
                        closure=closure,
                    )
                outcome = ReportResult(
                    raw, (self.clock.monotonic_ns() - started) // 1_000_000
                )
            except (ApiError, ClientError):
                outcome = ErrorClass.INFRASTRUCTURE
            except ReportInvalid as invalid:
                if report.builtin and invalid.execution_reason is None:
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
                outcome = ErrorClass.COMMAND_FAILED
                reason = (
                    ExecutionFailureReason.WORKER_SHUTDOWN
                    if self.stop.is_set()
                    else failure.execution_reason
                )
        elif request is not None:
            descriptor = self.channel.descriptor
            if request.repository is None:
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
                if isinstance(turn, SessionResult):
                    model = CLAUDE_MODEL if harness == "claude" else PI_MODEL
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
                elif failure.args == ("server_failed",):
                    reason = ExecutionFailureReason.NONZERO_EXIT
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
        await self._finish(client, claim, payload, closure, delivery, sink)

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
        finally:
            self.channel.delivery = None
