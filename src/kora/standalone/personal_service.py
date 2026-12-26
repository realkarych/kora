import asyncio
import os
import sys
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from ssl import SSLContext
from typing import Literal

from kora.api.action_status import RunActionsRoute
from kora.api.agent_execution import AgentExecution
from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.attempt_trace import AttemptTraceRoute
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_limits import READ
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import GraphServices, deployment_selection
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.api.run_cancellation import RunCancellationRoutes
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_inputs_route import RunInputsRoute
from kora.api.run_list_route import RunListRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.serving import (
    LOOPBACK,
    TLS_CERT_VARIABLE,
    TLS_KEY_VARIABLE,
    TLS_ORIGIN_VARIABLE,
    ServingFailure,
    ServingRefusal,
    loopback_tls,
    refuse,
    serve_sqlite,
)
from kora.api.weekly import WeeklyRunner
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.cli.app import kora_version, write_stderr
from kora.client.personal import (
    PersonalStartupRefusal,
    classify_executable_error,
    executable_refusal,
    supported_platform,
)
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.models.first_agent import FirstAgentInstallation, FirstAgentProvider
from kora.models.workers import WorkerRegistration
from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
)
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.harness.codex.coding import verify_coding_host
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import PersonalTurnError, verify_codex
from kora.plugins.harness.pi.coding import mcp_config
from kora.plugins.harness.pi.personal import verify_pi
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.protocols.time import Clock
from kora.runner.filesystem import FilesystemError
from kora.runner.identity import (
    IdentityObservation,
    IdentityState,
    NativeIdentityReader,
    complete_identity,
)
from kora.scheduler.loop import bounded_claim_scheduler
from kora.standalone._embedded_worker import EmbeddedWorkerBinding
from kora.standalone._startup import (
    CredentialOutputRequired,
    DatabaseUpgradeRequired,
    GroupLeaderRequired,
    StartupRefused,
    StateLocked,
    own_personal_state,
)
from kora.standalone._worker_credential import COMPONENT, WorkerCredential, activate
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_installation import InstallationRefused
from kora.standalone.agent_records import AgentRecords
from kora.standalone.console import InstalledConsole
from kora.standalone.personal_coding import CodingConfigurationError, PersonalCoding
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClaims,
    PersonalClient,
)
from kora.standalone.personal_installation import verify_personal_installation
from kora.standalone.personal_worker import PersonalWorker
from kora.standalone.report_result import (
    report_parameter_issue,
    selection_parameter_issue,
)
from kora.standalone.webhook_keys import webhook_keys
from kora.standalone.worker_dispatch import MAX_SLOTS, WorkerDispatch


class PersonalService:
    worker_type: type[PersonalWorker] = PersonalWorker

    def process_identity(self) -> IdentityObservation:
        return NativeIdentityReader().read(os.getpid())

    def __init__(
        self,
        database: Database,
        executable: Path,
        clock: Clock,
        diagnostics: ProcessDiagnostics,
        *,
        harness: Literal["codex", "pi"] = "codex",
        coding: PersonalCoding | None = None,
    ) -> None:
        self.coding = coding or PersonalCoding()
        self.harness: Literal["codex", "pi"] = harness
        self.database = database
        self.clock = clock
        self.diagnostics = diagnostics
        self.root = database.settings.sqlite_path.parent
        self.executable = executable
        self.identifiers = IdentifierGenerator(clock.now)
        self.records = AgentRecords(
            database, AgentArtifacts(self.root / "artifacts"), clock, self.identifiers
        )
        self.stop_requested = asyncio.Event()
        profile = installed_worker_profile("2000", heartbeat=True)
        if profile is None:
            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
        self.profile = profile
        self.capabilities = LocalRuntimeConfiguration(state_root=None).capabilities()
        self.selection = replace(
            deployment_selection(harness, self.capabilities),
            personal=True,
            coding_projects=self.coding.projects,
            report_parameter_issue=report_parameter_issue,
            selection_parameter_issue=selection_parameter_issue,
        )
        admission = installed_root_admission(
            database,
            profile.limits,
            clock.now,
            self.identifiers,
            self.selection,
            self.capabilities,
        )
        capacity = self.worker_type.capacity
        native_turn = (
            self.worker_type.pi_turn is PersonalWorker.pi_turn
            if harness == "pi"
            else self.worker_type.turn is PersonalWorker.turn
        )
        native_coding = (
            self.worker_type.pi_coding_turn is PersonalWorker.pi_coding_turn
            if harness == "pi"
            else self.worker_type.coding_turn is PersonalWorker.coding_turn
        )
        if (
            type(capacity) is not int
            or not 1 <= capacity <= MAX_SLOTS
            or (
                capacity > 1 and (native_turn or self.coding.projects and native_coding)
            )
        ):
            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
        self.capacity = capacity
        self.scheduler = bounded_claim_scheduler(
            replace(admission, global_limit=capacity),
            read_seconds=profile.limits.read_seconds,
            read_output=self.records.read_branch_output,
            closure_limits=(profile.limits.history, profile.limits.worker_bytes),
        )

    def application(
        self,
        preparer: DeploymentPreparer,
        console: InstalledConsole | None = None,
        *,
        webhook_secrets: Path | None = None,
    ) -> ApiExchange:
        database = self.database
        authentication = StaticTokenAuthenticator({}, database)
        deployment = GraphServices(database, preparer, self.selection, self.identifiers)
        self.scheduler.triggers = WeeklyRunner(deployment, self.clock).tick
        return create_application(
            authentication,
            self.diagnostics,
            self.clock,
            self.identifiers.new,
            deployment,
            webhook_keys=webhook_keys(webhook_secrets),
            run_list=RunListRoute(database, self.clock),
            run_cancellation=RunCancellationRoutes(
                database, self.identifiers, self.profile.limits, personal_codex=True
            ),
            run_cost=RunCostRoute(database, self.clock),
            run_inputs=RunInputsRoute(database),
            attempt_trace=AttemptTraceRoute(
                database, self.records.trace_request, self.records.trace_range
            ),
            run_actions=RunActionsRoute(database, self.clock),
            run_events=RunEventRoute(database, self.clock),
            run_result=RunResultRoute(database, self.records.read),
            run_artifacts=RunArtifactsRoute(database, self.clock),
            artifact_detail=ArtifactDetailRoute(database, self.clock),
            artifact_lineage=ArtifactLineageRoute(database, self.clock),
            console=console.routes(database, self.clock, authentication)
            if console
            else None,
            admission_initialization=AdmissionInitialization(
                database, self.clock, self.identifiers.new
            ),
        )

    def stop(self) -> None:
        self.stop_requested.set()
        self.scheduler.stop()

    async def recover(self) -> None:
        await self.scheduler.recover()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self.scheduler.run())
            try:
                await self._work()
            finally:
                self.stop()

    def _installation(self) -> FirstAgentInstallation:
        def selected(version: str) -> FirstAgentProvider:
            return FirstAgentProvider(
                selection_id=self.identifiers.new(),
                selection_revision=1,
                implementation_version=version,
            )

        location = self.root.stat()
        domain = sha256(f"{location.st_dev}:{location.st_ino}".encode()).hexdigest()
        return FirstAgentInstallation(
            execution_domain_id="domain-" + domain,
            runtime=selected(kora_version()),
            vcs=selected(kora_version()),
            harness=selected(
                PI_SUITE_VERSION if self.harness == "pi" else CODEX_VERSION
            ),
        )

    async def _work(self) -> None:
        database, clock, ids = self.database, self.clock, self.identifiers
        diagnostics = self.diagnostics
        log = diagnostics.logger(COMPONENT)
        limits = self.profile.limits
        runtimes = {"local": self.capabilities}
        observation = self.process_identity()
        process = observation.process
        if (
            observation.state != IdentityState.PRESENT
            or process is None
            or process.dead
            or not complete_identity(process.identity)
            or not process.identity.leads_group
        ):
            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
        installation = self._installation()
        async with AsyncExitStack() as resources:
            credential = await activate(database, clock, resources, diagnostics, log)
            registration = WorkerRegistration(
                name=credential.principal.owner,
                incarnation_id=ids.new(),
                runtime="local",
                execution_domain_id=installation.execution_domain_id,
                version=kora_version(),
                capacity=self.capacity,
                process=process.identity,
            )
            poll = WorkerClaimPoll(
                database,
                runtimes,
                clock,
                limits,
                self.profile.uncertainty,
                subgraphs=True,
            )
            await poll.recover_expiry(diagnostics)
            dispatch = WorkerDispatch(registration, ids, self.stop_requested)
            await dispatch.run(
                lambda: self._slot(installation, credential, poll, dispatch)
            )

    async def _slot(
        self,
        installation: FirstAgentInstallation,
        credential: WorkerCredential,
        poll: WorkerClaimPoll,
        dispatch: WorkerDispatch,
    ) -> None:
        task = asyncio.current_task()
        if task is None:
            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
        database, clock, ids = self.database, self.clock, self.identifiers
        diagnostics = self.diagnostics
        log = diagnostics.logger(COMPONENT)
        limits = self.profile.limits
        runtimes = {"local": self.capabilities}
        registration = dispatch.registration
        channel = PersonalChannel(harness=self.harness, coding=self.coding)
        async with AsyncExitStack() as resources:
            claims = PersonalClaims(
                poll,
                AgentExecution(database, clock, ids, limits, self.records),
                self.records,
                installation,
                channel,
                credential.principal,
                clock,
                log,
            )
            private = create_application(
                StaticTokenAuthenticator({}, database),
                diagnostics,
                clock,
                ids.new,
                worker_registration=WorkerRegistrationRoute(
                    database, runtimes, clock, diagnostics
                ),
                worker_claims=claims,
                single_claim=True,
                agent_transition=claims.transition,
                worker_usage=WorkerUsageRoute(
                    database,
                    READ,
                    clock,
                    ids,
                    lock_timeout_ms=1000,
                    personal_pi=self.harness == "pi",
                    personal_subgraphs=True,
                ),
                worker_heartbeat=WorkerHeartbeatRoute(
                    database,
                    limits.history,
                    limits.expiry,
                    clock,
                    ids,
                    worker_bytes=limits.worker_bytes,
                    read_timeout=limits.read_seconds,
                    lock_timeout_ms=1000,
                    personal_codex=True,
                ),
            )
            binding = EmbeddedWorkerBinding(
                task,
                credential.principal,
                registration.incarnation_id,
                registration.execution_domain_id,
            )
            resources.push_async_callback(binding.aclose)
            async with (
                PersonalClient(
                    "http://127.0.0.1",
                    credential.token,
                    asgi_app=private,
                    diagnostics=diagnostics,
                ) as client,
                AsyncExitStack() as recovery,
            ):
                worker = self.worker_type(
                    self.executable,
                    self.root / f"{self.harness}-registry",
                    installation,
                    registration,
                    channel,
                    clock,
                    self.stop_requested,
                    recovery,
                )
                await dispatch.serve(
                    client,
                    binding.client(private, credential.token, diagnostics=diagnostics),
                    lambda claim: worker.execute(client, claim),
                )


@dataclass(frozen=True, slots=True)
class PersonalConsole:
    origin: str | None
    tls_context: SSLContext | None


def personal_console(
    environment: Mapping[str, str], port: int
) -> PersonalConsole | None:
    options = {name for name in environment if name.startswith("KORA_API_")}
    if "KORA_DATABASE_URL" in environment or options - {
        "KORA_API_CONSOLE",
        "KORA_API_WEBHOOK_SECRETS",
        TLS_ORIGIN_VARIABLE,
        TLS_CERT_VARIABLE,
        TLS_KEY_VARIABLE,
    }:
        raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
    setting = environment.get("KORA_API_CONSOLE")
    if options <= {"KORA_API_CONSOLE"}:
        if setting == "0":
            return None
        if setting in (None, "1"):
            origin = f"http://{LOOPBACK}:{port}" if port else None
            return PersonalConsole(origin, None)
    if setting != "1":
        raise ServingFailure(ServingRefusal.CONSOLE_CONFIGURATION)
    if "KORA_API_WEBHOOK_SECRETS" in environment:
        webhook_keys(Path(environment["KORA_API_WEBHOOK_SECRETS"]))
    tls = loopback_tls(environment, port)
    return PersonalConsole(environment[TLS_ORIGIN_VARIABLE], tls)


PERSONAL_STARTUP_REFUSED: EventSpec = CATALOG.register(
    EventSpec(
        "standalone.personal_startup_refused",
        COMPONENT,
        Level.ERROR,
        "personal service startup refused",
        {"reason": FieldKind.STRING, "hint": FieldKind.STRING},
    )
)


def _refuse_personal(
    diagnostics: ProcessDiagnostics,
    log: ComponentLogger,
    reason: PersonalStartupRefusal,
    harness: str = "codex",
) -> int:
    fields = {"reason": reason.value}
    if reason is PersonalStartupRefusal.EXECUTABLE_SYMLINK:
        hint = "Use realpath and pass the resolved path to the executable."
        fields["hint"] = hint
        write_stderr(
            f"kora: KORA_PERSONAL_{harness.upper()} points to a symlink. {hint}\n"
        )
    elif reason is PersonalStartupRefusal.CREDENTIAL_OUTPUT_REQUIRED:
        fields["hint"] = "Redirect stdout to a new private file for the initial tokens."
    elif reason is PersonalStartupRefusal.GROUP_LEADER_REQUIRED:
        fields["hint"] = "Start kora api as the process group leader (PID = PGID)."
    diagnostics.logger(COMPONENT).emit(PERSONAL_STARTUP_REFUSED, **fields)
    return refuse(log, ServingRefusal.WORKER_CONFIGURATION, 78)


def serve_personal(
    executable: Path,
    port: int,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    log: ComponentLogger,
    preparer: DeploymentPreparer,
    *,
    console_settings: PersonalConsole | None,
    harness: Literal["codex", "pi"] = "codex",
    webhook_secrets: Path | None = None,
    managed_binding: str | None = None,
    coding_projects: str | None = None,
    search_path: str = os.defpath,
) -> int:
    service: PersonalService | None = None
    console: InstalledConsole | None = None

    def scheduler(database: Database) -> PersonalService:
        nonlocal service
        service = PersonalService(
            database, executable, clock, diagnostics, harness=harness, coding=coding
        )
        return service

    def application(database: Database) -> ApiExchange:
        if service is None or database is not service.database:
            raise ServingFailure(ServingRefusal.SCHEDULER_CONFIGURATION)
        return service.application(preparer, console, webhook_secrets=webhook_secrets)

    try:
        if not supported_platform():
            return _refuse_personal(
                diagnostics, log, PersonalStartupRefusal.UNSUPPORTED_PLATFORM
            )
        refusal = executable_refusal(executable)
        if refusal is not None:
            return _refuse_personal(diagnostics, log, refusal, harness)
        verify_personal_installation()
        try:
            coding = PersonalCoding.configured(
                coding_projects, search_path, Path.home()
            )
        except (CodingConfigurationError, OSError, UnicodeError):
            write_stderr(
                "kora: Invalid KORA_PERSONAL_CODING. Map each trusted project name "
                "to its absolute Git path, full rev and optional mcp boolean.\n"
            )
            return refuse(log, ServingRefusal.WORKER_CONFIGURATION, 78)
        if console_settings is not None:
            console = InstalledConsole.load(console_settings.origin)
        try:
            verify = verify_pi if harness == "pi" else verify_codex
            verify(executable)
        except OSError as error:
            return _refuse_personal(
                diagnostics, log, classify_executable_error(error), harness
            )
        if coding.projects and harness == "codex":
            try:
                verify_coding_host(Path(executable))
            except (OSError, PersonalTurnError):
                write_stderr(
                    "kora: Coding requires the matching codex-code-mode-host next "
                    "to Codex. Run kora install-agent codex.\n"
                )
                return refuse(log, ServingRefusal.WORKER_CONFIGURATION, 78)
        if harness == "pi" and any(project.mcp for project in coding.projects):
            try:
                mcp_config(Path.home() / ".pi/agent")
            except (OSError, PersonalTurnError):
                write_stderr(
                    "kora: Native Pi MCP requires a private, regular file you own. "
                    "Check ~/.pi/agent/mcp.json and set its mode to 0600.\n"
                )
                return refuse(log, ServingRefusal.WORKER_CONFIGURATION, 78)
        with own_personal_state(
            Path.cwd(), clock, diagnostics, sys.stdout, managed_binding=managed_binding
        ) as settings:
            return serve_sqlite(
                settings,
                port,
                log,
                application,
                preparer=preparer,
                worker_startup=True,
                make_scheduler=scheduler,
                tls_context=console_settings.tls_context if console_settings else None,
            )
    except ServingFailure as error:
        return refuse(log, error.reason, 78)
    except InstallationRefused:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.INSTALLATION_REFUSED
        )
    except PersonalTurnError:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.BINARY_MISMATCH
        )
    except CredentialOutputRequired:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.CREDENTIAL_OUTPUT_REQUIRED
        )
    except GroupLeaderRequired:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.GROUP_LEADER_REQUIRED
        )
    except StateLocked:
        return _refuse_personal(diagnostics, log, PersonalStartupRefusal.STATE_LOCKED)
    except DatabaseUpgradeRequired:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.DATABASE_UPGRADE_REQUIRED
        )
    except StartupRefused:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.STATE_PREPARATION_FAILED
        )
    except FilesystemError:
        return _refuse_personal(
            diagnostics, log, PersonalStartupRefusal.STATE_FILESYSTEM_ERROR
        )
    except OSError:
        return _refuse_personal(diagnostics, log, PersonalStartupRefusal.OS_ERROR)
