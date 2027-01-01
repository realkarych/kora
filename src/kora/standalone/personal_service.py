import asyncio
import os
import sys
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from ssl import SSLContext

from pydantic import MISSING
from sqlalchemy.exc import SQLAlchemyError

from kora.api.action_status import RunActionsRoute
from kora.api.agent_execution import AgentExecution
from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.attempt_trace import AttemptTraceRoute
from kora.api.benchmark_provider import RemoteBenchmark, configured_benchmark
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_limits import READ
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import GraphServices, deployment_selection
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.api.judge_worker import JudgeInstallation, configured_installation
from kora.api.personal_inbox import PersonalInboxRoutes
from kora.api.review_judge import Provider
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
from kora.api.worktrees import WorktreePruner
from kora.cli.app import kora_version, write_stderr
from kora.cli.first_use import VARIABLES, Harness
from kora.client.personal import (
    AGENT_HINTS,
    PersonalStartupRefusal,
    executable_refusal,
    supported_platform,
)
from kora.client.personal import classify_executable_error as classify_executable_error
from kora.db.connection import Database, DatabaseSnapshotRejected
from kora.db.identifiers import IdentifierGenerator
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.ir.agent_secrets import execution_nodes
from kora.ir.agent_workspace import PersonalHarness
from kora.ir.diagnostic_collection import DiagnosticCollection, DiagnosticCollector
from kora.ir.diagnostics import Diagnostic
from kora.ir.document import GraphDocument
from kora.ir.personal_dag import personal_extension
from kora.ir.personal_extensions import Discovery, PublicationSpec
from kora.ir.topology import AgentNode, CommandNode
from kora.models.first_agent import FirstAgentInstallation, FirstAgentProvider
from kora.models.worker_claims import WorkerClaim
from kora.models.workers import WorkerRegistration
from kora.models.worktrees import PruneRequest
from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
)
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.harness.claude.personal import claude_mcp_config
from kora.plugins.harness.codex.native_video import supports_video, supports_video_file
from kora.plugins.harness.codex.personal import PersonalTurnError
from kora.plugins.harness.codex.probes import probe_capabilities
from kora.plugins.harness.pi.personal import mcp_config
from kora.plugins.harness.video import video_executables
from kora.plugins.publisher.live import GitHubTools, live_bindings
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.plugins.vcs.git.github_app import assertion
from kora.plugins.vcs.git.github_http import GitHubTransportError, github_exchange
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.personal_capabilities import CapabilityRequirements
from kora.protocols.publisher import Binding, PublisherRefused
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
from kora.standalone.agent_records import AgentRecords
from kora.standalone.console import InstalledConsole
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClaims,
    PersonalClient,
)
from kora.standalone.personal_github import gh_exchange
from kora.standalone.personal_harness import VERSIONS
from kora.standalone.personal_judge import personal_judge
from kora.standalone.personal_outbox import PersonalOutbox
from kora.standalone.personal_publication import PersonalPublications
from kora.standalone.personal_recovery import PersonalRecovery
from kora.standalone.personal_repositories import (
    PersonalRepositories,
    RepositoryConfigurationError,
    local_file,
)
from kora.standalone.personal_worker import PersonalWorker
from kora.standalone.report_result import (
    report_parameter_issue,
    selection_parameter_issue,
)
from kora.standalone.webhook_keys import webhook_keys
from kora.standalone.worker_dispatch import MAX_SLOTS, WorkerDispatch

WORKTREE_PRUNE_DEFERRED = CATALOG.register(
    EventSpec(
        "standalone.worktree_prune.deferred",
        COMPONENT,
        Level.WARNING,
        "worktree ttl prune pass deferred",
        {"reason": FieldKind.STRING},
    )
)


class PersonalService:
    worker_type: type[PersonalWorker] = PersonalWorker

    def data_directory(self, database: Database) -> Path:
        return database.settings.sqlite_path.parent

    def process_identity(self) -> IdentityObservation:
        return NativeIdentityReader().read(os.getpid())

    def __init__(
        self,
        database: Database,
        executable: Path,
        clock: Clock,
        diagnostics: ProcessDiagnostics,
        *,
        harness: PersonalHarness = "codex",
        repositories: PersonalRepositories | None = None,
        worktree_ttl: int | None = None,
        environment: Mapping[str, str] = os.environ,
        additional_agents: Mapping[PersonalHarness, Path] | None = None,
        review_provider: Provider | None = None,
        judge_installation: JudgeInstallation | None = None,
        benchmark_provider: RemoteBenchmark | None = None,
    ) -> None:
        self.repositories = repositories or PersonalRepositories()
        self.worktree_ttl = worktree_ttl
        self.pruner = WorktreePruner(database, clock, self.repositories.prune)
        self.harness: PersonalHarness = harness
        self.database = database
        self.clock = clock
        self.diagnostics = diagnostics
        self.executable = executable
        self.executables: dict[PersonalHarness, Path] = dict(additional_agents or {})
        self.executables[harness] = executable
        self.review_provider = review_provider
        self.judge_installation = judge_installation
        self.benchmark_provider = benchmark_provider
        self.root = self.data_directory(database)
        self.environment = {
            k: environment[k] for k in ("HOME", "PATH") if k in environment
        }
        self.repositories = replace(
            self.repositories,
            media_root=Path(
                environment.get("KORA_MEDIA_ROOT", str(self.root / "media"))
            ),
            skills_root=Path(
                environment.get(
                    "KORA_SKILLS_ROOT",
                    str(Path(environment.get("HOME", "")) / ".codex" / "skills"),
                )
            ),
        )
        location = self.root.stat()
        domain = sha256(f"{location.st_dev}:{location.st_ino}".encode()).hexdigest()
        self.recovery = PersonalRecovery(self.root, "domain-" + domain, clock)
        self.identifiers = IdentifierGenerator(clock.now)
        self.records = AgentRecords(
            database,
            AgentArtifacts(self.root / "artifacts"),
            clock,
            self.identifiers,
            projects=self.repositories.projects,
        )
        self.stop_requested = asyncio.Event()
        self._claim_wake = asyncio.Event()
        self.publishers = environment.get("KORA_PERSONAL_PUBLISHERS")
        self.bindings: dict[str, Binding] = {}
        self.publications = PersonalPublications(
            PersonalOutbox(
                database, clock, self.identifiers, self.bindings, asyncio.Event()
            ),
            self.repositories,
        )
        profile = installed_worker_profile("2000", heartbeat=True)
        if profile is None:
            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
        self.profile = profile
        self.capabilities = LocalRuntimeConfiguration(state_root=None).capabilities()
        self.selection = replace(
            deployment_selection(harness, self.capabilities),
            personal=True,
            personal_harnesses=frozenset(self.executables),
            repository_grants=self.repositories.projects,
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
        native_turn = any(
            self.worker_type.operation(name) is PersonalWorker.operation(name)
            for name in self.executables
        )
        if (
            type(capacity) is not int
            or not 1 <= capacity <= MAX_SLOTS
            or (capacity > 1 and native_turn)
        ):
            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
        self.capacity = capacity
        self.scheduler = bounded_claim_scheduler(
            replace(admission, global_limit=capacity),
            read_seconds=profile.limits.read_seconds,
            read_output=self.records.read_branch_output,
            closure_limits=(profile.limits.history, profile.limits.worker_bytes),
        )
        self.scheduler.on_change = self._claim_wake.set

    def _check_capabilities(self, document: GraphDocument) -> DiagnosticCollection:
        findings = DiagnosticCollector()
        checked: set[bytes] = set()
        for name, node, path in execution_nodes(document):
            if not isinstance(node, (AgentNode, CommandNode)):
                continue
            signature = node.config.model_dump_json().encode()
            if signature in checked:
                continue
            checked.add(signature)
            failures: list[str] = []
            if isinstance(node, CommandNode):
                spec = personal_extension(
                    node.config.model_dump(mode="json", by_alias=True)
                )
                if isinstance(spec, Discovery):
                    root = self.repositories.media_root
                    if (
                        root is None
                        or not root.is_absolute()
                        or not os.access(root, os.R_OK | os.X_OK)
                        or not root.is_dir()
                    ):
                        failures.append("Set KORA_MEDIA_ROOT to a readable directory.")
                if isinstance(spec, PublicationSpec) and spec.mode == "live":
                    binding = self.bindings.get(spec.destination)
                    if binding is None or not binding.target.personal_direct:
                        failures.append(
                            "Install the live destination in KORA_PERSONAL_PUBLISHERS."
                        )
            else:
                config = node.config
                for harness, executable in self.executables.items():
                    if harness != config.harness:
                        continue
                    if not executable.is_file() or not os.access(executable, os.X_OK):
                        failures.append("Install the configured harness executable.")
                    required = (
                        () if config.required_mcp is MISSING else config.required_mcp
                    )
                    if config.media_mode == "native":
                        disabled = (
                            ()
                            if config.disabled_features is MISSING
                            else config.disabled_features
                        )
                        if harness != "codex" or not supports_video(
                            config.media_provider, disabled
                        ):
                            failures.append(
                                "Native video provider unavailable or disabled."
                            )
                    elif (
                        config.mcp is True
                        and probe_capabilities(
                            harness,
                            self.environment,
                            CapabilityRequirements(mcp_servers=required),
                        ).failure
                    ):
                        failures.append(
                            "Enable the required MCP servers in the harness."
                        )
                    break
                else:
                    failures.append("Configure the requested Personal harness.")
                if config.media_mode is not MISSING:
                    root = self.repositories.media_root
                    if (
                        root is None
                        or not root.is_absolute()
                        or not root.is_dir()
                        or not os.access(root, os.R_OK | os.X_OK)
                    ):
                        failures.append("Set KORA_MEDIA_ROOT to a readable directory.")
                if config.media_mode == "frames":
                    try:
                        video_executables(self.repositories.search_path)
                    except (OSError, ValueError):
                        failures.append("Add ffmpeg and ffprobe to the service PATH.")
                try:
                    if config.workspace.repo == "local":
                        if config.skills is not MISSING:
                            self.repositories.local_skills(config.skills)
                        if config.images is not MISSING:
                            for image in config.images:
                                local_file(self.repositories.media_root, image)
                    if config.media is not MISSING:
                        for attachment in config.media:
                            if not attachment.startswith("inputs."):
                                if (
                                    config.media_mode == "native"
                                    and not supports_video_file(Path(attachment))
                                ):
                                    failures.append(
                                        "Native video requires MP4 or WebM."
                                    )
                                local_file(self.repositories.media_root, attachment)
                except (OSError, ValueError, RuntimeError, WorktreeError):
                    failures.append(
                        "Check files under KORA_SKILLS_ROOT and KORA_MEDIA_ROOT."
                    )
            for hint in failures:
                findings.add(
                    Diagnostic(
                        code="IR028",
                        message=hint
                        if isinstance(node, AgentNode)
                        and node.config.media_mode is not MISSING
                        else "A required Personal capability is unavailable.",
                        path=(*path, "config"),
                        node=name,
                        hint=hint,
                    )
                )
        return findings.finish()

    def application(
        self,
        preparer: DeploymentPreparer,
        console: InstalledConsole | None = None,
        *,
        webhook_secrets: Path | None = None,
    ) -> ApiExchange:
        database = self.database
        authentication = StaticTokenAuthenticator({}, database)
        deployment = GraphServices(
            database,
            preparer,
            self.selection,
            self.identifiers,
            capability_check=self._check_capabilities,
        )
        self.scheduler.triggers = WeeklyRunner(deployment, self.clock).tick
        return create_application(
            authentication,
            self.diagnostics,
            self.clock,
            self.identifiers.new,
            deployment,
            webhook_keys=webhook_keys(webhook_secrets),
            worktree_pruner=self.pruner,
            run_list=RunListRoute(database, self.clock),
            run_cancellation=RunCancellationRoutes(
                database,
                self.identifiers,
                self.profile.limits,
                personal_codex=True,
                personal_exit=self.recovery.observe,
            ),
            run_cost=RunCostRoute(database, self.clock),
            run_inputs=RunInputsRoute(database),
            attempt_trace=AttemptTraceRoute(
                database, self.records.trace_request, self.records.trace_range
            ),
            run_actions=RunActionsRoute(database, self.clock),
            personal_inbox=PersonalInboxRoutes(database, self.clock),
            run_events=RunEventRoute(database, self.clock),
            review_provider=self.review_provider,
            judge_installation=self.judge_installation,
            benchmark_provider=self.benchmark_provider,
            run_result=RunResultRoute(
                database, self.records.read, self.records.read_step
            ),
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
        self._claim_wake.set()
        self.scheduler.stop()

    async def recover(self) -> None:
        await self.scheduler.recover()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self.scheduler.run())
            if self.worktree_ttl is not None:
                group.create_task(self._sweep(self.worktree_ttl))
            try:
                await self._work()
            finally:
                self.stop()

    async def _sweep(self, ttl: int) -> None:
        while not self.stop_requested.is_set():
            try:
                await self.pruner.prune(PruneRequest(older_than_seconds=ttl))
            except (SQLAlchemyError, DatabaseSnapshotRejected, OSError) as error:
                self.diagnostics.logger(COMPONENT).emit(
                    WORKTREE_PRUNE_DEFERRED, reason=type(error).__name__
                )
            try:
                async with asyncio.timeout(min(max(60, ttl), 3600)):
                    await self.stop_requested.wait()
            except TimeoutError:
                continue

    def _installation(
        self, harness: PersonalHarness | None = None
    ) -> FirstAgentInstallation:
        def selected(version: str) -> FirstAgentProvider:
            return FirstAgentProvider(
                selection_id=self.identifiers.new(),
                selection_revision=1,
                implementation_version=version,
            )

        return FirstAgentInstallation(
            execution_domain_id=self.recovery.domain,
            runtime=selected(kora_version()),
            vcs=selected(kora_version()),
            harness=selected(VERSIONS[harness or self.harness]),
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
        installations: dict[PersonalHarness, FirstAgentInstallation] = {
            name: self._installation(name) for name in self.executables
        }
        installation = installations[self.harness]
        async with AsyncExitStack() as resources:
            if self.publishers:
                try:
                    configured = resources.enter_context(
                        live_bindings(
                            Path(self.publishers),
                            diagnostics,
                            github=GitHubTools(
                                github_exchange,
                                GitHubTransportError,
                                assertion,
                                gh_exchange,
                            ),
                        )
                    )
                except PublisherRefused:
                    raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION) from None
                self.bindings.update(configured)
                resources.callback(self.bindings.clear)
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
                identifiers=ids,
                subgraphs=True,
                personal_exit=self.recovery.observe,
            )
            await poll.recover_expiry(diagnostics)
            dispatch = WorkerDispatch(
                registration, ids, self.stop_requested, wake=self._claim_wake
            )
            await self.publications.recover()
            outbox_task = (
                asyncio.create_task(self.publications.outbox.run(self.stop_requested))
                if self.bindings
                else None
            )
            try:
                await dispatch.run(
                    lambda: self._slot(installations, credential, poll, dispatch)
                )
            finally:
                self.stop_requested.set()
                self._claim_wake.set()
                self.publications.outbox.wake.set()
                if outbox_task is not None:
                    await outbox_task

    async def _slot(
        self,
        installations: Mapping[PersonalHarness, FirstAgentInstallation],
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
        channel = PersonalChannel(
            harness=self.harness,
            repositories=self.repositories,
            publications=self.publications,
        )
        async with AsyncExitStack() as resources:
            claims = PersonalClaims(
                poll,
                AgentExecution(database, clock, ids, limits, self.records),
                self.records,
                installations[self.harness],
                channel,
                credential.principal,
                clock,
                log,
                on_complete=self.scheduler.wake,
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
                    personal_pi="pi" in installations,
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
                workers = {
                    name: self.worker_type(
                        executable,
                        self.root / f"{name}-registry",
                        installations[name],
                        registration,
                        channel,
                        clock,
                        self.stop_requested,
                        recovery,
                    )
                    for name, executable in self.executables.items()
                }

                async def execute(claim: WorkerClaim) -> None:
                    name = self.harness
                    if claim.execution_context.kind == "agent":
                        required = claim.resolved_config.get("harness")
                        if (
                            required not in ("codex", "pi", "claude")
                            or required not in workers
                        ):
                            raise ServingFailure(ServingRefusal.WORKER_CONFIGURATION)
                        name = required
                    channel.harness = name
                    claims.installation = installations[name]
                    await workers[name].execute(client, claim)

                await dispatch.serve(
                    client,
                    binding.client(private, credential.token, diagnostics=diagnostics),
                    execute,
                )


@dataclass(frozen=True, slots=True)
class PersonalConsole:
    origin: str | None
    tls_context: SSLContext | None
    optional: bool = False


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
            return PersonalConsole(origin, None, optional=setting is None)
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
    if reason in AGENT_HINTS:
        fields["hint"] = AGENT_HINTS[reason]
    elif reason is PersonalStartupRefusal.EXECUTABLE_SYMLINK:
        hint = "Use realpath and pass the resolved path to the executable."
        fields["hint"] = hint
        write_stderr(
            f"kora: KORA_PERSONAL_{harness.upper()} contains a symlink loop. {hint}\n"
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
    harness: PersonalHarness = "codex",
    webhook_secrets: Path | None = None,
    managed_binding: str | None = None,
    repository_settings: str | None = None,
    search_path: str = os.defpath,
    environment: Mapping[str, str] = os.environ,
) -> int:
    service: PersonalService | None = None
    console: InstalledConsole | None = None

    def scheduler(database: Database) -> PersonalService:
        nonlocal service
        service = PersonalService(
            database,
            executable,
            clock,
            diagnostics,
            harness=harness,
            repositories=repositories,
            worktree_ttl=ttl,
            environment=environment,
            additional_agents=agents,
            review_provider=provider,
            judge_installation=judge_installation,
            benchmark_provider=benchmark_provider,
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
        try:
            configured_ttl = environment.get("KORA_WORKTREE_TTL_SECONDS")
            ttl = None
            if configured_ttl is not None:
                if (
                    not configured_ttl.isascii()
                    or not configured_ttl.isdecimal()
                    or len(configured_ttl) > 10
                    or not 1 <= int(configured_ttl) <= 2147483647
                ):
                    raise RepositoryConfigurationError()
                ttl = int(configured_ttl)
            worktrees = environment.get("KORA_WORKTREES_DIR")
            root = Path.cwd() / "worktrees" if worktrees is None else Path(worktrees)
            if (
                not root.is_absolute()
                or ".." in root.parts
                or not str(root).isprintable()
            ):
                raise RepositoryConfigurationError(
                    PersonalStartupRefusal.WORKTREES_DIRECTORY
                )
            repositories = PersonalRepositories.configured(
                repository_settings,
                search_path,
                Path.home(),
                worktrees=root,
                state=Path(environment.get("KORA_STATE_DIR", str(Path.cwd()))),
                commands=environment.get("KORA_COMMANDS"),
            )
        except RepositoryConfigurationError as error:
            return _refuse_personal(diagnostics, log, error.reason)
        except (OSError, UnicodeError):
            return _refuse_personal(
                diagnostics, log, PersonalStartupRefusal.CODING_CONFIGURATION
            )
        agents: dict[PersonalHarness, Path] = {harness: executable}
        for name, variable in VARIABLES.items():
            if name == harness:
                continue
            if variable in environment:
                refusal = executable_refusal(environment[variable])
                if refusal is not None:
                    return _refuse_personal(diagnostics, log, refusal, name)
                agents[name] = Path(environment[variable])
                continue
            candidate = Harness(name).discover(
                {**environment, "PATH": repositories.search_path}
            )
            if not isinstance(candidate, PersonalStartupRefusal):
                agents[name] = Path(candidate)
        try:
            judge_installation = configured_installation(environment, personal=True)
            benchmark_provider = configured_benchmark(environment)
            provider = personal_judge(
                environment, harness, executable, repositories.search_path
            )
        except ValueError:
            return refuse(log, ServingRefusal.WORKER_CONFIGURATION, 78)
        if console_settings is not None and (
            not console_settings.optional or InstalledConsole.available()
        ):
            console = InstalledConsole.load(console_settings.origin)
        if harness == "claude" and any(
            project.mcp for project in repositories.projects
        ):
            try:
                claude_mcp_config(Path.home() / ".claude")
            except (OSError, PersonalTurnError):
                return _refuse_personal(
                    diagnostics, log, PersonalStartupRefusal.CLAUDE_MCP
                )
        if harness == "pi" and any(project.mcp for project in repositories.projects):
            try:
                mcp_config(Path.home() / ".pi/agent")
            except (OSError, PersonalTurnError):
                return _refuse_personal(diagnostics, log, PersonalStartupRefusal.PI_MCP)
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
