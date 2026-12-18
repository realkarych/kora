import asyncio
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import ClassVar

from kora.api.agent_execution import AgentExecutionRefused
from kora.client import KoraClient
from kora.db.completion import complete
from kora.db.identifiers import IdentifierGenerator
from kora.ir import ErrorClass
from kora.models.first_agent import FirstAgentInstallation, prepare_personal_request
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest
from kora.models.worker_usage import UsageReport
from kora.models.workers import WorkerRegistration
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
    run_personal_turn,
)
from kora.plugins.harness.codex.personal_result import (
    PersonalResult,
    PersonalResultError,
    PersonalUsageSink,
    prepare_personal_result,
)
from kora.protocols.deadline_records import parsed_instant
from kora.protocols.time import Clock
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClient,
    TurnDelivery,
)
from kora.standalone.report_process import ReportInvalid, ReportProcessError, run_report
from kora.standalone.report_result import ReportResult, UnavailableReport


class WorkerDispatch:
    def __init__(
        self,
        registration: WorkerRegistration,
        identifiers: IdentifierGenerator,
        stop: asyncio.Event,
    ) -> None:
        self.registration = registration
        self.identifiers = identifiers
        self.stop = stop
        self.lock = asyncio.Lock()
        self.registered = False

    async def next_claim(
        self, client: PersonalClient, claims: KoraClient
    ) -> WorkerClaim | None:
        identity = self.registration
        async with self.lock:
            if self.stop.is_set():
                return None
            if not self.registered:
                worker = await client.register_worker(identity)
                if (
                    worker.worker_id != identity.name
                    or worker.incarnation_id != identity.incarnation_id
                ):
                    raise AgentExecutionRefused()
                self.registered = True
            while not self.stop.is_set():
                response = await claims.claim_worker(
                    identity.name,
                    WorkerClaimRequest(
                        runtime=identity.runtime,
                        incarnation_id=identity.incarnation_id,
                        execution_domain_id=identity.execution_domain_id,
                        max=1,
                        claim_id=self.identifiers.new(),
                    ),
                )
                if response.claim is not None:
                    return response.claim
                try:
                    async with asyncio.timeout(0.5):
                        await self.stop.wait()
                except TimeoutError:
                    continue
        return None


@dataclass(frozen=True, slots=True)
class PersonalWorker:
    executable: Path
    registry: Path
    installation: FirstAgentInstallation
    registration: WorkerRegistration
    channel: PersonalChannel
    clock: Clock
    stop: asyncio.Event

    capacity: ClassVar[int] = 1
    turn = staticmethod(run_personal_turn)

    async def run(
        self, dispatch: WorkerDispatch, client: PersonalClient, claims: KoraClient
    ) -> None:
        while (claim := await dispatch.next_claim(client, claims)) is not None:
            await self.execute(client, claim)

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
        report = self.channel.report
        if claim.execution_context.kind == "command":
            if report is None:
                raise AgentExecutionRefused()
            payload = report.sealed(claim, self.installation)
        else:
            if report is not None:
                raise AgentExecutionRefused()
            request = prepare_personal_request(
                claim, self.installation, version=CODEX_VERSION
            )
            payload = request.payload
        attempt = claim.attempt_id
        await client.transition(attempt, "seal", payload)
        digest = "sha256:" + sha256(payload).hexdigest()
        heartbeat = WorkerHeartbeat(
            lease_epoch=grant.lease_epoch, dispatcher_id=grant.dispatcher_id
        )
        lease = await client.heartbeat_attempt(attempt, heartbeat)
        if lease.desired_state != "run" or lease.mode != "execute":
            raise AgentExecutionRefused()
        closure = PersonalClosure(
            registry=self.registry,
            grant=grant,
            history=claim.grant_history,
            attempt_id=attempt,
        )
        now = self.clock.now()
        budget = min(90.0, (lease.lease_until - now).total_seconds() - 15)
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
        if isinstance(report, UnavailableReport):
            await complete(asyncio.to_thread(closure.reserve))
            await complete(asyncio.to_thread(closure.not_started, self.clock.now()))
            outcome = ErrorClass.ARTIFACT_INVALID
        elif report is not None:
            try:
                raw = await run_report(
                    payload=report.stdin(),
                    deadline=asyncio.get_running_loop().time() + budget,
                    stop=self.stop,
                    closure=closure,
                )
                outcome = ReportResult(
                    raw, (self.clock.monotonic_ns() - started) // 1_000_000
                )
            except ReportInvalid:
                outcome = ErrorClass.ARTIFACT_INVALID
            except ReportProcessError:
                outcome = ErrorClass.COMMAND_FAILED
        elif request is not None:
            sink = PersonalUsageSink()
            try:
                turn = await self.turn(
                    executable=self.executable,
                    prompt=request.prompt,
                    output_schema=request.schema,
                    sink=sink,
                    deadline=asyncio.get_running_loop().time() + budget,
                    stop=self.stop,
                    closure=closure,
                )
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
            except PersonalTurnError:
                outcome = ErrorClass.HARNESS_ERROR
            except PersonalResultError:
                outcome = ErrorClass.ARTIFACT_INVALID
            if isinstance(outcome, PersonalResult):
                rows, coverage = outcome.usage, outcome.usage_coverage
            else:
                rows = sink.ledger.rows()
                coverage = sink.ledger.coverage(result_seen=False)
            await client.report_usage(
                attempt,
                UsageReport(
                    lease_epoch=grant.lease_epoch,
                    dispatcher_id=grant.dispatcher_id,
                    rows=rows,
                    coverage=coverage,
                ),
            )
        else:
            raise AgentExecutionRefused()
        if closure.evidence is None:
            raise AgentExecutionRefused()
        closed = await client.heartbeat_attempt(
            attempt,
            WorkerHeartbeat(
                lease_epoch=grant.lease_epoch,
                dispatcher_id=grant.dispatcher_id,
                evidence=closure.evidence,
                grant_history_complete=claim.grant_history,
            ),
        )
        if (
            closed.desired_state != "run"
            or closed.grant_history_verified != claim.grant_history
        ):
            raise AgentExecutionRefused()
        self.channel.delivery = TurnDelivery(attempt, digest, outcome)
        try:
            await client.transition(attempt, "complete", payload)
        finally:
            self.channel.delivery = None
