import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

from kora.api.agent_execution import AgentExecutionRefused
from kora.client import ApiError, KoraClient
from kora.db.identifiers import IdentifierGenerator
from kora.engine.team_execution import TeamExecution
from kora.ir import ErrorClass
from kora.ir.node import ExecutionFailureReason
from kora.models.first_agent import FirstAgentInstallation, prepare_team_request
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest
from kora.models.worker_usage import UsageReport
from kora.models.workers import WorkerRegistration
from kora.plugins.harness.codex.personal_result import (
    PersonalResultError,
    prepare_agent_artifacts,
)
from kora.plugins.harness.trace_capture import observing
from kora.protocols.deadline_records import parsed_instant
from kora.protocols.evidence import ClosureEvidence, EvidenceScope
from kora.protocols.harness import SessionResult
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.protocols.time import Clock
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClient,
    TurnDelivery,
)
from kora.standalone.trace_capture import capture_for
from kora.standalone.worker_cancellation import (
    cancellation_requested,
    cancelled_completion,
    cancelled_grant,
    check_grant,
    confirm_cancellation,
    report_closure,
    retire_refused_seal,
    retire_unstarted,
)


@dataclass(frozen=True, slots=True, repr=False)
class TeamTurn:
    request_digest: str
    model: str
    session: SessionResult
    closure: ClosureEvidence


class DispatchCancelled(Exception):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class CancelledTurn:
    closure: ClosureEvidence


class TeamSupervisor(Protocol):
    def confirmed(
        self, installation: FirstAgentInstallation, registration: WorkerRegistration
    ) -> bool: ...

    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn | CancelledTurn: ...


@dataclass(frozen=True, slots=True, repr=False)
class TeamWorker:
    installation: FirstAgentInstallation
    registration: WorkerRegistration
    execution: TeamExecution
    supervisor: TeamSupervisor
    channel: PersonalChannel
    client: PersonalClient
    claims: KoraClient
    clock: Clock
    identifiers: IdentifierGenerator
    stop: asyncio.Event
    dispatch: Callable[[WorkerClaim, str], Awaitable[None]]

    def _require_supervisor(self) -> None:
        check = self.execution.recorded_supervisor
        if self.execution.recorded_profile is not None and (
            self.execution.harness != "codex"
            or check is None
            or not check(self.supervisor)
        ):
            raise AgentExecutionRefused()

    async def claim(self) -> WorkerClaim | None:
        self._require_supervisor()
        identity = self.registration
        if not self.execution.confirmed():
            raise AgentExecutionRefused()
        response = await self.claims.claim_worker(
            identity.name,
            WorkerClaimRequest(
                runtime=identity.runtime,
                incarnation_id=identity.incarnation_id,
                execution_domain_id=identity.execution_domain_id,
                max=1,
                claim_id=self.identifiers.new(),
            ),
        )
        return response.claim

    async def next_claim(self) -> WorkerClaim:
        while not self.stop.is_set():
            claim = await self.claim()
            if claim is not None:
                return claim
            try:
                async with asyncio.timeout(0.5):
                    await self.stop.wait()
            except TimeoutError:
                continue

        raise AgentExecutionRefused()

    async def run_once(self) -> None:
        await self.execute(await self.next_claim())

    async def execute(self, claim: WorkerClaim) -> None:
        self._require_supervisor()
        settled = False
        try:
            await self._execute(claim)
            settled = True
        finally:
            if not settled:
                self.stop.set()

    async def _execute(self, claim: WorkerClaim) -> None:
        grant = claim.current_grant
        if (
            grant.worker_id != self.registration.name
            or grant.incarnation_id != self.registration.incarnation_id
            or grant.process != self.registration.process
            or grant.execution_domain_id != self.installation.execution_domain_id
            or grant.dispatcher_id != claim.dispatcher_id
            or grant.lease_epoch != claim.lease_epoch
            or claim.namespace_id != self.execution.namespace_id
            or self.channel.harness != self.execution.harness
            or not self.execution.confirmed()
        ):
            raise AgentExecutionRefused()
        payload = prepare_team_request(
            claim,
            self.installation,
            version=self.channel.version,
            harness=self.channel.harness,
        ).payload
        attempt = claim.attempt_id
        digest = "sha256:" + sha256(payload).hexdigest()
        lease = await check_grant(self.client, claim)
        if await retire_unstarted(
            self.client, claim, lease, self.supervisor, self.clock
        ):
            self.channel.retire(claim)
            return
        if (
            lease.desired_state != "run"
            or lease.mode != "execute"
            or "seal_request" not in lease.permitted_actions
        ):
            raise AgentExecutionRefused()
        try:
            await self.client.transition(attempt, "seal", payload)
        except ApiError as error:
            if not await retire_refused_seal(
                error, self.client, claim, self.supervisor, self.clock
            ):
                raise
            self.channel.retire(claim)
            return
        now = self.clock.now()
        budget = min(90.0, (lease.lease_until - now).total_seconds() - 15)
        if self.execution.recorded_profile is not None:
            budget = min(budget, 30.0)
        stall = claim.limits.get("stall_after_us")
        if not isinstance(stall, str) or not stall.isdecimal():
            raise AgentExecutionRefused()
        budget = min(budget, int(stall) / 1_000_000)
        if claim.deadline.value is not None:
            value = claim.deadline.value
            budget = min(
                budget,
                (parsed_instant(value.at) - now).total_seconds()
                - int(value.clock_uncertainty_us) / 1_000_000,
            )
        if budget <= 0 or not self.execution.confirmed():
            raise AgentExecutionRefused()
        started = self.clock.monotonic_ns()
        deadline = asyncio.get_running_loop().time() + budget
        authorized = False
        cancelled = False

        async def authorize() -> None:
            nonlocal authorized, cancelled
            self._require_supervisor()
            if authorized or cancelled:
                raise AgentExecutionRefused()
            try:
                await self.dispatch(claim, digest)
            except AgentExecutionRefused:
                try:
                    fresh = await check_grant(self.client, claim)
                except ApiError:
                    raise AgentExecutionRefused() from None
                if not cancellation_requested(claim, fresh):
                    raise
                cancelled = True
                raise DispatchCancelled() from None
            authorized = True

        descriptor = self.channel.descriptor
        capture = capture_for(
            descriptor.attempt_trace_version if descriptor else None,
            self.channel.harness,
            team=True,
        )
        with observing(capture):
            async with asyncio.timeout_at(deadline):
                self._require_supervisor()
                turn = await self.supervisor.run(
                    payload,
                    grant,
                    claim.grant_history,
                    deadline=deadline,
                    stop=self.stop,
                    authorize=authorize,
                )
        if isinstance(turn, CancelledTurn):
            if not cancelled or not self.execution.confirmed():
                raise AgentExecutionRefused()
            await confirm_cancellation(self.client, claim, turn.closure)
            self.channel.retire(claim)
            return
        duration = self.clock.monotonic_ns() - started
        result = turn.session
        runtime = turn.closure.runtime
        expected_scopes = (
            (EvidenceScope.CONTAINER_CGROUP_V2,)
            if self.registration.runtime == "docker"
            else (
                EvidenceScope.LEADER_GROUP_ENV_SWEEP,
                EvidenceScope.SUBREAPER_LEADER_GROUP_ENV_SWEEP,
            )
        )
        if (
            not authorized
            or turn.request_digest != digest
            or result.harness != self.channel.harness
            or result.installed_version != self.channel.version
            or result.billing_class != "api_key"
            or any(
                row.billing_class != "api_key" or row.model != turn.model
                for row in result.usage
            )
            or runtime is None
            or runtime.attempt_id != attempt
            or runtime.execution_domain_id != grant.execution_domain_id
            or len(turn.closure.dispatchers) != 1
            or turn.closure.dispatchers[0].dispatcher_key()
            != (grant.dispatcher_id, grant.lease_epoch)
            or runtime.scope not in expected_scopes
            or (
                self.registration.runtime == "docker"
                and (
                    runtime.container is None
                    or runtime.container.labels.request_digest != digest
                )
            )
        ):
            raise AgentExecutionRefused()
        usage = UsageReport(
            lease_epoch=grant.lease_epoch,
            dispatcher_id=grant.dispatcher_id,
            rows=result.usage,
            coverage=result.usage_coverage,
        )
        closed = await report_closure(self.client, claim, turn.closure, usage=usage)
        if cancelled_grant(claim, closed):
            self.channel.retire(claim)
            return
        if (
            closed.desired_state != "run"
            or closed.grant_history_verified != claim.grant_history
            or "report_result" not in closed.permitted_actions
        ):
            raise AgentExecutionRefused()
        if (
            result.turns != 1
            or not result.denials_complete
            or result.denials.total
            or result.policy_bypass
            or duration > budget * 1_000_000_000
            or self.stop.is_set()
        ):
            outcome = ErrorClass.HARNESS_ERROR
        else:
            try:
                outcome = prepare_agent_artifacts(
                    result,
                    model=turn.model,
                    price=claim.price_table,
                    worker_id=grant.worker_id,
                    attempt_id=attempt,
                    node_path=claim.node_path,
                    duration_ms=duration // 1_000_000,
                    request_digest=digest,
                )
            except PersonalResultError as failure:
                outcome = failure.error_class
        reason = ExecutionFailureReason.WORKER_SHUTDOWN if self.stop.is_set() else None
        self.channel.delivery = TurnDelivery(
            attempt,
            digest,
            outcome,
            reason,
            trace=capture.finish() if capture else None,
        )
        try:
            await self.client.transition(attempt, "complete", payload)
        except ApiError as error:
            if not cancelled_completion(error):
                raise
            self.channel.retire(claim)
        finally:
            self.channel.delivery = None
