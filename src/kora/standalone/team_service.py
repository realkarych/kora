import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.action_status import RunActionsRoute
from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.attempt_trace import AttemptTraceRoute
from kora.api.benchmark_provider import configured_benchmark
from kora.api.candidates import CandidateRoutes
from kora.api.evaluation_plan import Environment
from kora.api.evaluation_runner import EvaluationRunner
from kora.api.evaluations import EvaluationRoutes
from kora.api.exchange import ApiExchange
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_limits import READ
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_protection import (
    ProtectGraph,
    ProtectionSettings,
    configure_protection,
)
from kora.api.graph_services import GraphServices, deployment_selection
from kora.api.inbox import InboxRoutes
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.api.judge_worker import configured_installation
from kora.api.review_judge import configured_judge
from kora.api.run_cancellation import RunCancellationRoutes
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_inputs_route import RunInputsRoute
from kora.api.run_list_route import RunListRoute
from kora.api.run_patches import RunPatchesRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.team_routes import TeamRoutes
from kora.api.weekly import WeeklyRunner
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.db.connection import Database, Dialect
from kora.db.identifiers import IdentifierGenerator, Randomness, is_identifier
from kora.db.reads import token_by_digest
from kora.db.standalone_worker import (
    has_personal_authority,
    lock_postgresql_worker_token,
)
from kora.db.team_authorization_schema import team_authorization_available
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.custom_publishers import PublicationPlan
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.engine.worker_registration import (
    Registration,
    RegistrationConflict,
    recover_registration,
)
from kora.models.first_agent import FirstAgentInstallation
from kora.models.worker_claims import WorkerClaim
from kora.models.workers import WorkerRegistration
from kora.observability import ProcessDiagnostics
from kora.plugins.authentication.static_token import (
    StaticTokenAuthenticator,
    checked_authority,
)
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.plugins.runtime.local.team_codex import OfflineResponses
from kora.protocols.authentication import NamespaceGrant, Principal
from kora.protocols.time import Clock
from kora.runner.identity import complete_identity
from kora.scheduler.loop import Scheduler, first_claim_scheduler
from kora.standalone._embedded_worker import EmbeddedWorkerBinding
from kora.standalone._worker_credential import COMPONENT, WorkerCredential
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from kora.standalone.personal_exchange import (
    PersonalChannel,
    PersonalClaims,
    PersonalClient,
)
from kora.standalone.recorded_topics import RecordedTopics
from kora.standalone.team_supervisor import qualify_offline_codex, qualify_offline_pi
from kora.standalone.team_worker import TeamSupervisor, TeamWorker
from kora.standalone.webhook_keys import webhook_keys


def _require_worker_principal(
    principal: Principal, registration: WorkerRegistration, grant: NamespaceGrant
) -> None:
    if (
        principal.kind != "service"
        or principal.owner != registration.name
        or principal.namespaces != (grant,)
        or principal.runtime != registration.runtime
        or principal.approve
        or principal.platform
    ):
        raise AgentExecutionRefused()


class TeamService:
    def __init__(
        self,
        database: Database,
        namespace_id: str,
        artifacts: Path | AgentArtifacts,
        clock: Clock,
        diagnostics: ProcessDiagnostics,
        *,
        harness: Literal["codex", "pi"] = "codex",
    ) -> None:
        self.harness: Literal["codex", "pi"] = harness
        profile = installed_worker_profile("2000", heartbeat=True)
        if profile is None or not is_identifier(namespace_id):
            raise AgentExecutionRefused()
        self.profile = profile
        self.database = database
        self.namespace_id = namespace_id
        self.clock = clock
        self.diagnostics = diagnostics
        self.identifiers = IdentifierGenerator(clock.now)
        self.records = AgentRecords(
            database,
            AgentArtifacts(artifacts) if isinstance(artifacts, Path) else artifacts,
            clock,
            self.identifiers,
            namespace_id,
        )
        self.capabilities = LocalRuntimeConfiguration(state_root=None).capabilities()
        self.selection = replace(
            deployment_selection(harness, self.capabilities), team_agent=True
        )
        self.admission = installed_root_admission(
            database,
            profile.limits,
            clock.now,
            self.identifiers,
            self.selection,
            self.capabilities,
        )
        self.publication: PublicationPlan | None = None
        self.execution: TeamExecution | None = None
        self.scheduler: Scheduler | None = None
        self.evaluations: EvaluationRunner | None = None

    async def _check_database(self) -> None:
        async with self.database.read_snapshot() as reader:
            if not await team_authorization_available(
                reader
            ) or await has_personal_authority(reader):
                raise AgentExecutionRefused()

    async def application(
        self,
        preparer: DeploymentPreparer,
        team: TeamRoutes,
        *,
        webhook_secrets: Path | None = None,
        protection: ProtectionSettings | None = None,
        namespace: str = "default",
        randomness: Randomness = token_bytes,
    ) -> ApiExchange:
        await self._check_database()
        deployment = GraphServices(
            self.database,
            preparer,
            replace(
                self.selection,
                recorded_codex=self.execution is not None
                and self.execution.checked_reviews,
            ),
            self.identifiers,
            self.execution,
        )
        protected_name = None
        if protection is not None:
            protected_name = await configure_protection(
                deployment, self.clock, namespace, self.namespace_id, protection
            )
        self.evaluations = None
        if self.scheduler is not None and self.execution is not None:
            weekly = WeeklyRunner(deployment, self.clock)
            if (
                isinstance(protection, ProtectGraph)
                and protected_name is not None
                and self.selection.harness == "codex"
                and self.execution.harness == "codex"
                and self.execution.recorded_profile is not None
            ):
                routes = CandidateRoutes(
                    deployment, self.clock, protection, team.console
                )
                self.evaluations = EvaluationRunner(
                    Environment(
                        routes,
                        protection,
                        self.execution,
                        namespace,
                        protected_name,
                        randomness,
                    ),
                    self.records.evaluation_result,
                    self.profile.limits,
                )

            runner = self.evaluations

            async def tick() -> bool:
                if await weekly.tick():
                    return True
                if runner is None or self.evaluations is not runner:
                    return False
                return await runner.tick() or (
                    self.evaluations is runner
                    and await ExperimentRunner(EvaluationRoutes(runner)).tick()
                )

            self.scheduler.triggers = tick
        return create_application(
            team.authenticator,
            self.diagnostics,
            self.clock,
            self.identifiers.new,
            deployment,
            webhook_keys=webhook_keys(webhook_secrets),
            run_list=RunListRoute(self.database, self.clock),
            run_cancellation=RunCancellationRoutes(
                self.database, self.identifiers, self.profile.limits
            ),
            run_cost=RunCostRoute(self.database, self.clock),
            run_inputs=RunInputsRoute(self.database),
            attempt_trace=AttemptTraceRoute(
                self.database, self.records.trace_request, self.records.trace_range
            ),
            run_actions=RunActionsRoute(self.database, self.clock),
            run_patches=RunPatchesRoute(self.database),
            run_events=RunEventRoute(self.database, self.clock),
            review_provider=configured_judge(os.environ),
            judge_installation=configured_installation(os.environ),
            benchmark_provider=configured_benchmark(os.environ),
            run_result=RunResultRoute(
                self.database, self.records.read, self.records.read_step
            ),
            run_artifacts=RunArtifactsRoute(self.database, self.clock),
            artifact_detail=ArtifactDetailRoute(self.database, self.clock),
            artifact_lineage=ArtifactLineageRoute(self.database, self.clock),
            team=team,
            protection=protection,
            evaluations=EvaluationRoutes(self.evaluations)
            if self.evaluations
            else None,
            inbox=InboxRoutes(
                team.console,
                self.namespace_id,
                self.records.review,
                self.identifiers,
                self.profile.limits,
            ),
        )

    @asynccontextmanager
    async def offline_worker(
        self,
        credential: WorkerCredential,
        *,
        executable: Path,
        registry: Path,
        responses: OfflineResponses,
    ) -> AsyncGenerator[TeamWorker]:
        await self._check_database()
        qualify = qualify_offline_pi if self.harness == "pi" else qualify_offline_codex
        async with (
            qualify(
                credential.principal.owner,
                self.identifiers,
                executable,
                registry,
                responses,
                self.clock,
                self.diagnostics,
            ) as supervisor,
            self.worker(
                credential, supervisor.installation, supervisor.registration, supervisor
            ) as worker,
        ):
            yield worker

    @asynccontextmanager
    async def worker(
        self,
        credential: WorkerCredential,
        installation: FirstAgentInstallation,
        registration: WorkerRegistration,
        supervisor: TeamSupervisor,
    ) -> AsyncGenerator[TeamWorker]:
        task = asyncio.current_task()
        principal = credential.principal
        channel = PersonalChannel(harness=self.harness)
        grant = NamespaceGrant(namespace_id=self.namespace_id, transcripts=False)
        await self._check_database()
        if (
            task is None
            or self.execution is not None
            or registration.runtime != "local"
            or registration.capacity != 1
            or not registration.process.leads_group
            or not complete_identity(registration.process)
            or registration.execution_domain_id != installation.execution_domain_id
            or installation.harness.implementation_version != channel.version
            or (
                type(supervisor) is RecordedTopics
                and (self.harness != "codex" or self.selection.harness != "codex")
            )
        ):
            raise AgentExecutionRefused()
        _require_worker_principal(principal, registration, grant)
        if supervisor.confirmed(installation, registration) is not True:
            raise AgentExecutionRefused()
        stop = asyncio.Event()

        def confirmed() -> bool:
            return (
                self.execution is execution
                and (not recorded or matches(supervisor))
                and not stop.is_set()
                and not task.done()
                and not task.cancelling()
                and supervisor.confirmed(installation, registration) is True
            )

        digest = sha256(credential.token.encode()).hexdigest()
        expected = Registration(
            registration.name,
            registration.incarnation_id,
            registration.runtime,
            registration.execution_domain_id,
            registration.version,
            registration.capacity,
            registration.process,
        )

        async def authorized(connection: AsyncConnection) -> bool:
            row = await token_by_digest(connection, digest)
            stored = checked_authority(row) if row is not None else None
            return (
                stored is not None
                and stored.principal == principal
                and (stored.expires_at is None or self.clock.now() < stored.expires_at)
            )

        async def current(connection: AsyncConnection, lock: bool) -> bool:
            if (
                lock
                and self.database.dialect is Dialect.POSTGRESQL
                and not await lock_postgresql_worker_token(
                    connection, principal.owner, principal.token_id
                )
            ):
                return False
            if not await authorized(connection):
                return False
            try:
                await recover_registration(connection, expected, principal)
            except RegistrationConflict:
                return False
            return True

        async def permits_recorded(connection: AsyncConnection, run_id: str) -> bool:
            runner = self.evaluations
            if runner is None or runner.env.team is not execution:
                return False
            allowed = await runner.permits(connection, run_id)
            if not allowed and self.evaluations is runner:
                allowed = await ExperimentRunner(EvaluationRoutes(runner)).permits(
                    connection, run_id
                )
            return allowed and self.evaluations is runner and confirmed()

        pinned = supervisor.profile if type(supervisor) is RecordedTopics else ""

        def matches(instance: object) -> bool:
            return (
                instance is supervisor
                and type(instance) is RecordedTopics
                and instance.profile == pinned
            )

        recorded = type(supervisor) is RecordedTopics
        execution = TeamExecution(
            self.harness,
            registration.runtime,
            registration.name,
            registration.incarnation_id,
            registration.execution_domain_id,
            confirmed,
            self.namespace_id,
            current,
            publication=self.publication,
            recorded_supervisor=matches if recorded else None,
            recorded_profile=pinned if recorded else None,
            recorded_prompts=frozenset(key for key, _ in supervisor.replies)
            if type(supervisor) is RecordedTopics
            else frozenset(),
            recorded_topic=supervisor.accepts_topic
            if type(supervisor) is RecordedTopics
            else None,
            recorded_claim=permits_recorded if recorded else None,
        )
        database, clock, ids = self.database, self.clock, self.identifiers
        diagnostics = self.diagnostics
        runtimes = {"local": self.capabilities}
        limits = self.profile.limits
        claims = PersonalClaims(
            WorkerClaimPoll(
                database,
                runtimes,
                clock,
                limits,
                self.profile.uncertainty,
                identifiers=ids,
                team=execution,
            ),
            AgentExecution(database, clock, ids, limits, self.records, team=execution),
            self.records,
            installation,
            channel,
            principal,
            clock,
            diagnostics.logger(COMPONENT),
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
                database, READ, clock, ids, lock_timeout_ms=1000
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
            ),
        )
        scheduler = first_claim_scheduler(
            replace(
                self.admission,
                installation=replace(
                    self.selection, recorded_codex=execution.checked_reviews
                ),
            ),
            read_seconds=limits.read_seconds,
            team=execution,
        )
        binding = EmbeddedWorkerBinding(
            task,
            principal,
            registration.incarnation_id,
            registration.execution_domain_id,
        )
        async with AsyncExitStack() as resources:
            resources.callback(diagnostics.register_secret(credential.token).release)
            resources.push_async_callback(binding.aclose)
            client = await resources.enter_async_context(
                PersonalClient(
                    "http://127.0.0.1",
                    credential.token,
                    asgi_app=private,
                    diagnostics=diagnostics,
                )
            )
            async with database.read_snapshot() as reader:
                if not await authorized(reader):
                    raise AgentExecutionRefused()
            await AdmissionInitialization(database, clock, ids.new).initialize(
                diagnostics
            )
            await claims.recover_expiry(diagnostics)
            await scheduler.recover()
            registered = await client.register_worker(registration)
            if (
                self.execution is not None
                or registered.worker_id != registration.name
                or registered.incarnation_id != registration.incarnation_id
                or supervisor.confirmed(installation, registration) is not True
            ):
                raise AgentExecutionRefused()
            async with database.read_snapshot() as reader:
                if not await current(reader, False):
                    raise AgentExecutionRefused()

            async def dispatch(claim: WorkerClaim, digest: str) -> None:
                await claims.execution.require_team_dispatch(claim, principal, digest)

            worker = TeamWorker(
                installation,
                registration,
                execution,
                supervisor,
                channel,
                client,
                binding.client(private, credential.token, diagnostics=diagnostics),
                clock,
                ids,
                stop,
                dispatch,
            )
            async with asyncio.TaskGroup() as group:
                group.create_task(scheduler.run())
                self.scheduler = scheduler
                self.execution = execution
                try:
                    yield worker
                finally:
                    self.scheduler = None
                    self.execution = None
                    self.evaluations = None
                    stop.set()
                    scheduler.stop()
