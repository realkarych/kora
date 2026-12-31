from __future__ import annotations

import asyncio
import math
import signal
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Final, Literal, Protocol

from pydantic import TypeAdapter, ValidationError

from kora.client import KoraClient
from kora.client.errors import ApiError, ClientError
from kora.client.settings import CA_BUNDLE_VARIABLE, URL_VARIABLE
from kora.client.team_http_worker import WORKER_AUTH_VARIABLE, TeamHttpWorkerClient
from kora.client.transport import TOKEN, direct_origin, verified_context
from kora.ir.agent_workspace import pinned_workspace, trusted_command
from kora.ir.cost import UsageCoverage, UsageRow
from kora.models.errors import ApiErrorCode
from kora.models.graphs import OpaqueObject
from kora.models.team_http_worker import (
    WorkerAgentCompleteRequest,
    WorkerAgentCompleteResponse,
    WorkerAgentResultPayload,
    WorkerAgentSealRequest,
    WorkerCommandResult,
    WorkerErrorValue,
    WorkerInputsRequest,
    WorkerPatch,
)
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest
from kora.models.worker_usage import UsageReport
from kora.models.workers import WorkerName, WorkerRegistration
from kora.observability import (
    CATALOG,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
    SecretAdmissionError,
)
from kora.plugins.harness.trace_capture import observing
from kora.protocols.attempt_trace import TRACE_VERSION
from kora.protocols.deadline_records import parsed_instant
from kora.protocols.evidence import (
    ClosureEvidence,
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.identity import Identifier, ProcessIdentity
from kora.protocols.time import Clock, SystemClock
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.trace_capture import capture_for
from kora.standalone.worker_cancellation import (
    cancelled_completion,
    cancelled_grant,
    check_grant,
    report_closure,
    retire_refused_seal,
    retire_unstarted,
    watch_attempt,
)

if TYPE_CHECKING:
    from kora.standalone.team_docker_worker import DockerHost
    from kora.standalone.team_local_worker import LocalWorker

WORKER_ID_ENV: Final = "KORA_WORKER_ID"
WORKER_INCARNATION_ENV: Final = "KORA_WORKER_INCARNATION_ID"
WORKER_DOMAIN_ENV: Final = "KORA_WORKER_EXECUTION_DOMAIN_ID"
WORKER_RUNTIME_ENV: Final = "KORA_WORKER_RUNTIME"
WORKER_DEFAULT_RUNTIME: Final = "local"
EXIT_CONFIGURATION: Final = 78
EXIT_INTERRUPT: Final = 130
EXIT_FAILURE: Final = 1

FORBIDDEN_WORKER_ENV: Final[frozenset[str]] = frozenset(
    {
        "KORA_DATABASE_URL",
        "KORA_TEAM_S3_ACCESS_KEY_ID",
        "KORA_TEAM_S3_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    }
)

_WORKER_NAME_ADAPTER: TypeAdapter[WorkerName] = TypeAdapter(WorkerName)
_IDENTIFIER_ADAPTER: TypeAdapter[Identifier] = TypeAdapter(Identifier)
_COMPONENT: Final = CATALOG.register_component("team_worker_http")
WORKER_REFUSED: Final = CATALOG.register(
    EventSpec(
        "team_worker_http.refused",
        _COMPONENT,
        Level.ERROR,
        "team HTTP worker refused startup or work",
        {
            "reason": FieldKind.STRING,
            "mismatch": FieldKind.STRING,
            "failure": FieldKind.STRING,
        },
    )
)
WORKER_STOPPED: Final = CATALOG.register(
    EventSpec(
        "team_worker_http.stopped",
        _COMPONENT,
        Level.INFO,
        "team HTTP worker stopped",
        {"completed": FieldKind.INTEGER},
    )
)


class _RequestPreparer(Protocol):
    def __call__(self, claim: WorkerClaim, /) -> bytes: ...


class _IdentifierSource(Protocol):
    def new(self) -> str: ...


class WorkerExecutionRefused(ValueError):
    """Raised when a decoupled HTTP worker refuses or cannot complete an attempt."""

    def __init__(self) -> None:
        super().__init__("worker execution was refused")


class HttpWorkerConfigError(ValueError):
    """Raised when the decoupled HTTP worker configuration is invalid."""

    def __init__(
        self, reason: str, *, mismatch: Literal["runtime.incarnation_id"] | None = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.mismatch = mismatch


@dataclass(frozen=True, slots=True, repr=False)
class HttpWorkerSettings:
    """Validated settings for the decoupled HTTPS team worker."""

    origin: str
    worker_id: str
    incarnation_id: str | None
    execution_domain_id: str
    runtime: str = WORKER_DEFAULT_RUNTIME
    ca_bundle: Path | None = None
    poll_interval: float = 0.5
    request_timeout: float = 15.0
    token: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class WorkerExecutionOutcome:
    """Result, usage, and closure evidence produced by an attempt execution."""

    result: WorkerAgentResultPayload | None = None
    command: WorkerCommandResult | None = None
    error_class: WorkerErrorValue | None = None
    usage: tuple[UsageRow, ...] = ()
    usage_coverage: UsageCoverage | None = None
    closure: ClosureEvidence | None = None
    patch: bytes | None = None
    change: OpaqueObject | None = None
    workspace_unavailable: bool = False

    def __post_init__(self) -> None:
        if (
            sum(
                item is not None
                for item in (self.command, self.result, self.error_class)
            )
            != 1
        ):
            raise ValueError("Exactly one worker outcome is required.")


class HttpWorkerExecutor(Protocol):
    """Runtime executor invoked by the HTTP worker loop after sealing an attempt."""

    async def execute(
        self,
        claim: WorkerClaim,
        request_payload: bytes,
        *,
        deadline: float,
        stop: asyncio.Event,
    ) -> WorkerExecutionOutcome: ...


def read_http_worker_settings(
    environment: Mapping[str, str],
    *,
    url: str | None = None,
    worker_id: str | None = None,
    incarnation_id: str | None = None,
    execution_domain_id: str | None = None,
    runtime: str | None = None,
    ca_bundle: str | None = None,
    poll_interval: float = 0.5,
    request_timeout: float = 15.0,
) -> HttpWorkerSettings:
    """Validate decoupled worker settings and refuse any DB or S3 credentials."""
    if not FORBIDDEN_WORKER_ENV.isdisjoint(environment):
        raise HttpWorkerConfigError("forbidden_worker_credentials")

    origin = url if url is not None else environment.get(URL_VARIABLE, "")
    if not origin:
        raise HttpWorkerConfigError("missing_url")
    try:
        parsed_origin = direct_origin(origin)
    except ClientError:
        raise HttpWorkerConfigError("invalid_url") from None
    if parsed_origin.scheme != "https":
        raise HttpWorkerConfigError("https_required")

    token = environment.get(WORKER_AUTH_VARIABLE, "")
    if not token:
        raise HttpWorkerConfigError("missing_worker_token")
    if TOKEN.fullmatch(token) is None:
        raise HttpWorkerConfigError("invalid_worker_token")

    raw_worker_id = (
        worker_id if worker_id is not None else environment.get(WORKER_ID_ENV, "")
    )
    if not raw_worker_id:
        raise HttpWorkerConfigError("missing_worker_id")
    try:
        checked_worker_id = _WORKER_NAME_ADAPTER.validate_python(raw_worker_id)
    except ValidationError:
        raise HttpWorkerConfigError("invalid_worker_id") from None

    checked_incarnation = (
        incarnation_id
        if incarnation_id is not None
        else environment.get(WORKER_INCARNATION_ENV)
    )
    if checked_incarnation is not None:
        try:
            checked_incarnation = _IDENTIFIER_ADAPTER.validate_python(
                checked_incarnation
            )
        except ValidationError:
            raise HttpWorkerConfigError("invalid_incarnation_id") from None

    domain_id = (
        execution_domain_id
        if execution_domain_id is not None
        else environment.get(WORKER_DOMAIN_ENV, "")
    )
    if not domain_id:
        raise HttpWorkerConfigError("invalid_execution_domain_id")
    try:
        checked_domain = _IDENTIFIER_ADAPTER.validate_python(domain_id)
    except ValidationError:
        raise HttpWorkerConfigError("invalid_execution_domain_id") from None

    checked_runtime = (
        runtime
        if runtime is not None
        else environment.get(WORKER_RUNTIME_ENV, WORKER_DEFAULT_RUNTIME)
    )
    if not checked_runtime:
        raise HttpWorkerConfigError("invalid_runtime")

    raw_bundle = (
        ca_bundle if ca_bundle is not None else environment.get(CA_BUNDLE_VARIABLE)
    )
    checked_bundle: Path | None = None
    if raw_bundle is not None:
        if raw_bundle == "":
            raise HttpWorkerConfigError("invalid_ca_bundle")
        checked_bundle = Path(raw_bundle)
        try:
            verified_context(checked_bundle)
        except ClientError:
            raise HttpWorkerConfigError("invalid_ca_bundle") from None

    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise HttpWorkerConfigError("invalid_poll_interval")
    if not math.isfinite(request_timeout) or request_timeout <= 0:
        raise HttpWorkerConfigError("invalid_request_timeout")

    return HttpWorkerSettings(
        origin=origin,
        worker_id=checked_worker_id,
        incarnation_id=checked_incarnation,
        execution_domain_id=checked_domain,
        runtime=checked_runtime,
        ca_bundle=checked_bundle,
        poll_interval=poll_interval,
        request_timeout=request_timeout,
        token=token,
    )


def compute_budget(
    claim: WorkerClaim,
    lease_until_seconds: float,
    stall_value: object,
    *,
    renewable: bool = False,
) -> float:
    budget = (
        900.0
        if renewable and claim.execution_context.kind == "agent"
        else min(90.0, lease_until_seconds - 15.0)
    )
    is_trusted_command = renewable and trusted_command(claim.resolved_config)
    if is_trusted_command:
        timeout = claim.resolved_config.get("timeout_seconds")
        if type(timeout) is not int or not 1 <= timeout <= 1800:
            raise WorkerExecutionRefused()
        budget = float(timeout)
    if (
        not isinstance(stall_value, str)
        or not stall_value.isascii()
        or not stall_value.isdecimal()
        or len(stall_value) > 20
    ):
        raise WorkerExecutionRefused()
    if is_trusted_command:
        return budget
    return min(budget, int(stall_value) / 1_000_000)


class TeamHttpWorkerLoop:
    """Stateless HTTPS worker loop submitting seal and complete exclusively via HTTP."""

    def __init__(
        self,
        *,
        worker_id: str,
        incarnation_id: str,
        execution_domain_id: str,
        runtime: str,
        version: str,
        process: ProcessIdentity,
        control: KoraClient,
        worker_http: TeamHttpWorkerClient,
        executor: HttpWorkerExecutor | LocalWorker,
        prepare_request: _RequestPreparer | None,
        clock: Clock,
        identifiers: _IdentifierSource,
        stop: asyncio.Event | None = None,
        poll_interval: float = 0.5,
    ) -> None:
        self.registration = WorkerRegistration(
            name=worker_id,
            incarnation_id=incarnation_id,
            runtime=runtime,
            execution_domain_id=execution_domain_id,
            version=version,
            capacity=1,
            process=process,
        )
        self.control = control
        self.worker_http = worker_http
        self.executor = executor
        self.prepare_request = prepare_request
        self.clock = clock
        self.identifiers = identifiers
        self.stop = asyncio.Event() if stop is None else stop
        self.poll_interval = poll_interval
        self._registered = False

    async def register(self) -> None:
        """Register this worker incarnation with the team server over HTTPS."""
        if self._registered:
            return
        response = await self.control.register_worker(self.registration)
        if (
            response.worker_id != self.registration.name
            or response.incarnation_id != self.registration.incarnation_id
        ):
            raise WorkerExecutionRefused()
        self._registered = True

    async def claim(self) -> WorkerClaim | None:
        """Poll for one claim matching this worker's bound identity."""
        await self.register()
        response = await self.control.claim_worker(
            self.registration.name,
            WorkerClaimRequest(
                runtime=self.registration.runtime,
                incarnation_id=self.registration.incarnation_id,
                execution_domain_id=self.registration.execution_domain_id,
                max=1,
                claim_id=self.identifiers.new(),
            ),
        )
        return response.claim

    async def execute_claim(
        self, claim: WorkerClaim
    ) -> WorkerAgentCompleteResponse | None:
        """Execute one claimed attempt over HTTPS, never fabricating closure."""
        grant = claim.current_grant
        if (
            grant.worker_id != self.registration.name
            or grant.incarnation_id != self.registration.incarnation_id
            or grant.execution_domain_id != self.registration.execution_domain_id
            or grant.dispatcher_id != claim.dispatcher_id
            or grant.lease_epoch != claim.lease_epoch
            or grant.process is None
            or grant.process.model_dump() != self.registration.process.model_dump()
            or claim.execution_context.runtime != self.registration.runtime
        ):
            raise WorkerExecutionRefused()
        if self.stop.is_set():
            return None

        docker = None
        if self.registration.runtime == "docker":
            from kora.standalone.team_docker_recovery import recover_docker
            from kora.standalone.team_docker_worker import DockerWorkerExecutor

            if not isinstance(self.executor, DockerWorkerExecutor):
                raise WorkerExecutionRefused()
            docker = self.executor
            if claim.mode == "recover":
                await recover_docker(self.control, docker, claim)
                return None

        from kora.standalone.team_local_inputs import local_request
        from kora.standalone.team_local_worker import LocalWorker

        attempt_id = claim.attempt_id
        local = self.executor if isinstance(self.executor, LocalWorker) else None

        lease = await check_grant(self.control, claim)
        if await retire_unstarted(
            self.control, claim, lease, self.executor, self.clock
        ):
            return None
        if (
            lease.desired_state != "run"
            or lease.mode != "execute"
            or "seal_request" not in lease.permitted_actions
            or lease.publication is not None
            or (
                (docker is not None or local is not None)
                and (
                    lease.grant_history != claim.grant_history
                    or lease.grant_history_verified is not None
                    or lease.lease_until <= self.clock.now()
                )
            )
        ):
            raise WorkerExecutionRefused()
        if self.stop.is_set():
            return None

        def binding(digest: str | None = None) -> WorkerInputsRequest:
            return WorkerInputsRequest(
                worker_id=grant.worker_id,
                incarnation_id=grant.incarnation_id,
                execution_domain_id=grant.execution_domain_id,
                dispatcher_id=grant.dispatcher_id,
                lease_epoch=grant.lease_epoch,
                request_digest=digest,
            )

        work = None
        inputs = None
        try:
            if local is not None:
                project = pinned_workspace(claim.resolved_config)
                if project is not None and claim.resolved_rev is None:
                    registered = next(
                        (
                            r
                            for r in local.repositories.repositories
                            if r.project.permits(project)
                        ),
                        None,
                    )
                    if registered is None:
                        raise WorkerExecutionRefused()
                    revision = await registered.resolve(project.rev)
                    claim = claim.model_copy(update={"resolved_rev": revision})
                inputs = await self.worker_http.inputs(attempt_id, binding())
                work = local_request(
                    claim, inputs, local.harness, local.repositories.projects
                )
                payload = work.payload
            elif self.prepare_request is not None:
                payload = self.prepare_request(claim)
            else:
                raise WorkerExecutionRefused()
            digest_hex = sha256(payload).hexdigest()
            seal_response = await self.worker_http.seal(
                attempt_id,
                WorkerAgentSealRequest(
                    worker_id=grant.worker_id,
                    incarnation_id=grant.incarnation_id,
                    execution_domain_id=grant.execution_domain_id,
                    dispatcher_id=grant.dispatcher_id,
                    lease_epoch=grant.lease_epoch,
                    request_digest=digest_hex,
                    resolved_rev=claim.resolved_rev,
                    attempt_trace_version=TRACE_VERSION,
                ),
            )
        except ApiError as error:
            if await retire_refused_seal(
                error, self.control, claim, self.executor, self.clock
            ):
                return None
            raise
        if (
            local is not None
            and inputs is not None
            and seal_response.resolved_rev is not None
            and seal_response.resolved_rev != claim.resolved_rev
        ):
            claim = claim.model_copy(
                update={"resolved_rev": seal_response.resolved_rev}
            )
            work = local_request(
                claim, inputs, local.harness, local.repositories.projects
            )
            digest_hex = sha256(work.payload).hexdigest()
        if (
            seal_response.attempt_id != attempt_id
            or seal_response.request_digest != digest_hex
        ):
            raise WorkerExecutionRefused()

        lease = await check_grant(self.control, claim)
        if await retire_unstarted(
            self.control, claim, lease, self.executor, self.clock
        ):
            return None
        if (
            lease.desired_state != "run"
            or lease.mode != "execute"
            or lease.publication is not None
            or (
                (docker is not None or local is not None)
                and (
                    lease.grant_history != claim.grant_history
                    or lease.grant_history_verified is not None
                )
            )
        ):
            raise WorkerExecutionRefused()

        now = self.clock.now()
        budget = compute_budget(
            claim,
            (lease.lease_until - now).total_seconds(),
            claim.limits.get("stall_after_us"),
            renewable=local is not None,
        )
        if claim.deadline.value is not None:
            value = claim.deadline.value
            budget = min(
                budget,
                (parsed_instant(value.at) - now).total_seconds()
                - int(value.clock_uncertainty_us) / 1_000_000,
            )
        if budget <= 0 or self.stop.is_set():
            return None

        deadline = asyncio.get_running_loop().time() + budget
        capture = capture_for(
            seal_response.attempt_trace_version,
            claim.resolved_config.get("harness"),
            team=True,
            attached=docker is not None,
        )
        cancellation = False
        try:
            if docker is not None:
                from kora.standalone.team_docker_cancellation import DockerExecution

                execution = DockerExecution(
                    self.control, docker, claim, deadline, self.stop, self.poll_interval
                )
                with observing(capture):
                    outcome = await execution.run(payload)
                if outcome is None:
                    return None
                cancellation = execution.cancelled
            elif isinstance(self.executor, LocalWorker):
                if work is None or local is None:
                    raise WorkerExecutionRefused()

                async def authorize() -> None:
                    if (
                        await self.worker_http.inputs(attempt_id, binding(digest_hex))
                        != inputs
                    ):
                        raise WorkerExecutionRefused()

                heartbeat = WorkerHeartbeat(
                    lease_epoch=claim.lease_epoch, dispatcher_id=claim.dispatcher_id
                )
                async with watch_attempt(
                    self.stop,
                    self.clock,
                    self.control,
                    attempt_id,
                    heartbeat,
                    lease_until=lease.lease_until,
                    history=claim.grant_history,
                ) as stopping:
                    with observing(capture):
                        outcome = await local.execute_local(
                            claim,
                            work,
                            deadline=deadline,
                            stop=stopping,
                            authorize=authorize,
                        )
            else:
                with observing(capture):
                    async with asyncio.timeout_at(deadline):
                        outcome = await self.executor.execute(
                            claim, payload, deadline=deadline, stop=self.stop
                        )
        except asyncio.CancelledError:
            self.stop.set()
            raise

        if local is None and docker is None and self.stop.is_set():
            return None
        if outcome.closure is None:
            raise WorkerExecutionRefused()
        runtime = outcome.closure.runtime
        if docker is not None:
            dispatchers = outcome.closure.dispatchers
            if (
                not (
                    isinstance(runtime, NormalCompletionQuiescence)
                    or (
                        isinstance(runtime, TerminationReceipt)
                        and outcome.error_class in ("timeout", "infrastructure")
                    )
                )
                or runtime.scope != EvidenceScope.CONTAINER_CGROUP_V2
                or runtime.attempt_id != attempt_id
                or runtime.execution_domain_id != grant.execution_domain_id
                or runtime.container is None
                or (runtime.container.oom_killed and outcome.result is not None)
                or runtime.container.labels.request_digest != "sha256:" + digest_hex
                or len(dispatchers) != 1
                or dispatchers[0].dispatcher_key()
                != (grant.dispatcher_id, grant.lease_epoch)
                or dispatchers[0].quiescence.worker_incarnation_id
                != grant.incarnation_id
                or dispatchers[0].provenance != "registry_acknowledgement"
                or outcome.closure.publication is not None
            ):
                raise WorkerExecutionRefused()
        elif runtime is not None and runtime.scope == EvidenceScope.CONTAINER_CGROUP_V2:
            raise WorkerExecutionRefused()

        usage = None
        if outcome.usage_coverage is not None:
            usage = UsageReport(
                lease_epoch=grant.lease_epoch,
                dispatcher_id=grant.dispatcher_id,
                rows=outcome.usage,
                coverage=outcome.usage_coverage,
            )

        closed = await report_closure(self.control, claim, outcome.closure, usage=usage)
        if docker is not None and (
            closed.grant_history is not None
            or closed.publication is not None
            or closed.lease_until <= self.clock.now()
        ):
            raise WorkerExecutionRefused()
        if cancelled_grant(claim, closed):
            return None
        if (
            cancellation
            or closed.desired_state != "run"
            or closed.mode != "execute"
            or closed.publication is not None
            or closed.grant_history_verified != claim.grant_history
            or "report_result" not in closed.permitted_actions
        ):
            raise WorkerExecutionRefused()
        if self.stop.is_set():
            if docker is None and local is None:
                return None
            if local is None or outcome.error_class is None:
                outcome = WorkerExecutionOutcome(error_class="infrastructure")

        patch = None
        if seal_response.patch_mode is not None and outcome.result is not None:
            if (
                work is None
                or work.agent is None
                or work.agent.repository is None
                or outcome.patch is None
            ):
                raise WorkerExecutionRefused()
            patch = WorkerPatch.capture(
                attempt_id,
                work.agent.repository.resolved_rev or work.agent.repository.rev,
                outcome.patch,
                seal_response.patch_mode,
            )
            if outcome.change is not None:
                patch = patch.model_copy(update={"change": outcome.change})
        try:
            completion = WorkerAgentCompleteRequest(
                worker_id=grant.worker_id,
                incarnation_id=grant.incarnation_id,
                execution_domain_id=grant.execution_domain_id,
                dispatcher_id=grant.dispatcher_id,
                lease_epoch=grant.lease_epoch,
                request_digest=digest_hex,
                result=outcome.result,
                command=outcome.command,
                error_class=outcome.error_class,
                failure_reason="workspace_unavailable"
                if outcome.workspace_unavailable
                else None,
                patch=patch,
            )
            trace = capture.finish() if capture else None
            if trace is not None:
                completion = completion.with_attempt_trace(seal_response, trace)
            return await self.worker_http.complete(attempt_id, completion)
        except ApiError as error:
            if not cancelled_completion(error):
                raise
            return None

    async def run(self, *, once: bool = False) -> int:
        """Poll for and execute claims until stopped or once mode finishes."""
        completed = 0
        await self.register()
        while not self.stop.is_set():
            claim = await self.claim()
            if claim is None:
                if once:
                    break
                try:
                    async with asyncio.timeout(self.poll_interval):
                        await self.stop.wait()
                except TimeoutError:
                    continue
                break
            response = await self.execute_claim(claim)
            if response is not None:
                completed += 1
            if once:
                break
        return completed


async def run_http_worker(
    settings: HttpWorkerSettings,
    diagnostics: ProcessDiagnostics,
    clock: Clock,
    *,
    executor: HttpWorkerExecutor | LocalWorker,
    prepare_request: _RequestPreparer | None,
    process: ProcessIdentity,
    version: str,
    once: bool = False,
) -> int:
    """Connect to serve-team over HTTPS and run the worker loop cleanly."""
    from kora.db.identifiers import IdentifierGenerator

    identifiers = IdentifierGenerator(clock.now)
    incarnation = (
        settings.incarnation_id
        if settings.incarnation_id is not None
        else identifiers.new()
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    interrupted = False

    def handle_signal(signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        if signum == signal.SIGINT:
            interrupted = True
        loop.call_soon_threadsafe(stop.set)

    previous = {
        sig: signal.signal(sig, handle_signal)
        for sig in (signal.SIGINT, signal.SIGTERM)
    }
    log = diagnostics.logger(_COMPONENT)
    registration = None
    try:
        token = settings.token
        try:
            registration = diagnostics.register_secret(token)
        except SecretAdmissionError:
            raise HttpWorkerConfigError("invalid_worker_token") from None
        token_env = {WORKER_AUTH_VARIABLE: token}
        async with (
            TeamHttpWorkerClient.from_environment(
                settings.origin,
                token_env,
                request_timeout=settings.request_timeout,
                ca_bundle=settings.ca_bundle,
            ) as worker_http,
            KoraClient(
                settings.origin,
                token,
                request_timeout=settings.request_timeout,
                ca_bundle=settings.ca_bundle,
                diagnostics=diagnostics,
            ) as control,
        ):
            worker = TeamHttpWorkerLoop(
                worker_id=settings.worker_id,
                incarnation_id=incarnation,
                execution_domain_id=settings.execution_domain_id,
                runtime=settings.runtime,
                version=version,
                process=process,
                control=control,
                worker_http=worker_http,
                executor=executor,
                prepare_request=prepare_request,
                clock=clock,
                identifiers=identifiers,
                stop=stop,
                poll_interval=settings.poll_interval,
            )
            completed = await worker.run(once=once)
    finally:
        if registration is not None:
            registration.release()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    log.emit(WORKER_STOPPED, completed=completed)
    return EXIT_INTERRUPT if interrupted else 0


def run_worker_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    stderr: Callable[[str], None],
    *,
    url: str | None = None,
    worker_id: str | None = None,
    incarnation_id: str | None = None,
    execution_domain_id: str | None = None,
    runtime: str | None = None,
    claude: bool = False,
    docker_config: str | None = None,
    docker_host: DockerHost | None = None,
    ca_bundle: str | None = None,
    once: bool = False,
) -> int:
    """Run the HTTPS worker with a bound local or Docker runtime."""
    log = diagnostics.logger(_COMPONENT)
    try:
        settings = read_http_worker_settings(
            environment,
            url=url,
            worker_id=worker_id,
            incarnation_id=incarnation_id,
            execution_domain_id=execution_domain_id,
            runtime=runtime,
            ca_bundle=ca_bundle,
        )
        try:
            registration = diagnostics.register_secret(settings.token)
        except SecretAdmissionError:
            raise HttpWorkerConfigError("invalid_worker_token") from None
        try:
            from kora.cli.app import kora_version

            clock = SystemClock()
            if settings.runtime == "docker" and docker_config:
                from kora.standalone.team_docker_worker import open_docker_worker

                executor = open_docker_worker(
                    Path(docker_config),
                    settings,
                    diagnostics,
                    clock,
                    host=docker_host,
                    require_claude=claude,
                )
                prepare = executor.prepare_request
            elif (
                settings.runtime == "local"
                and not docker_config
                and settings.incarnation_id is not None
            ):
                from kora.standalone.team_local_worker import open_local_worker

                executor = open_local_worker(
                    environment, diagnostics, clock, claude=claude
                )
                prepare = None
            else:
                raise HttpWorkerConfigError("worker_runtime_unavailable")
        finally:
            registration.release()
        return asyncio.run(
            run_http_worker(
                settings,
                diagnostics,
                clock,
                executor=executor,
                prepare_request=prepare,
                process=executor.process,
                version=kora_version(),
                once=once,
            )
        )
    except HttpWorkerConfigError as error:
        if error.mismatch is None:
            log.emit(WORKER_REFUSED, reason=error.reason)
        else:
            log.emit(WORKER_REFUSED, reason=error.reason, mismatch=error.mismatch)
        stderr(f"kora: worker startup refused ({error.reason})\n")
        return EXIT_CONFIGURATION
    except (
        ApiError,
        ClientError,
        WorkerExecutionRefused,
        TimeoutError,
        FirstAgentMismatch,
        ValidationError,
    ) as error:
        failure = type(error).__name__
        if isinstance(error, ApiError) and error.code in tuple(ApiErrorCode):
            failure = ApiErrorCode(error.code).value
        elif isinstance(error, ClientError):
            failure = error.reason.value
        log.emit(WORKER_REFUSED, reason="worker_execution_refused", failure=failure)
        stderr("kora: worker execution refused\n")
        return EXIT_FAILURE
