import asyncio
import ipaddress
import os
import re
import signal
import ssl
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError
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
from kora.api.benchmark_provider import RemoteBenchmark, configured_benchmark
from kora.api.bound_inbox import BoundInboxRoutes
from kora.api.console_assets import ConsoleAssetError, load_console_assets
from kora.api.exchange import COMPONENT, ApiExchange
from kora.api.graph_deployment_limits import READ
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_protection import (
    ProtectionSettings,
    configure_protection,
    parse_protection,
)
from kora.api.graph_services import GraphServices, deployment_selection
from kora.api.inbox import InboxRoutes
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.api.judge_worker import JudgeInstallation, configured_installation
from kora.api.review_judge import RemoteJudge, configured_judge
from kora.api.routes import RouteName
from kora.api.run_cancellation import RunCancellationRoutes
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_inputs_route import RunInputsRoute
from kora.api.run_list_route import RunListRoute
from kora.api.run_patches import RunPatchesRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.serving import (
    LOOPBACK,
    ApiServer,
    ServingFailure,
    ServingSignals,
    own_server_logs,
    own_signal_wakeup,
)
from kora.api.team_admin_routes import (
    INSTANCE_ADMIN_ENV,
    TeamAdminRoutes,
    parse_instance_admins,
)
from kora.api.team_routes import TeamRoutes
from kora.api.weekly import WeeklyRunner
from kora.api.worker_agent_http import (
    TeamRequestPreparer,
    WorkerAgentHttpRoute,
    WorkerAgentStore,
)
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.db.attempt_patches import expire_patches, patches_due
from kora.db.completion import complete
from kora.db.connection import (
    WRITER_ENTRY_NATIVE_ERRORS,
    Database,
    DatabaseConfigurationError,
    DatabaseSettings,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
    Dialect,
    read_database_settings,
)
from kora.db.identifiers import IdentifierGenerator
from kora.db.migrations import database_is_at_head
from kora.db.reads import namespace_by_name
from kora.db.standalone_worker import (
    has_personal_authority,
    team_worker_authority_current,
)
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.team_bootstrap import TeamBootstrapInputError, validate_namespace_name
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.locks import LockError
from kora.engine.repair_plan import RepairPlan
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.ir.agent_workspace import (
    RepositoryGrant,
    command_profiles,
    project_name,
    repository_grant,
)
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.first_agent import (
    FirstAgentInstallation,
    FirstAgentProvider,
    prepare_docker_team_request,
)
from kora.models.worker_claims import WorkerClaim
from kora.models.workers import WorkerName
from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
)
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.runtime.docker import (
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    validate_image_ref,
)
from kora.plugins.runtime.docker import provider_metadata as docker_metadata
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.plugins.vcs.git import GitHeadReader
from kora.plugins.vcs.git import provider_metadata as git_metadata
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import Identifier
from kora.protocols.time import Clock
from kora.scheduler.loop import Scheduler, bounded_claim_scheduler
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from kora.standalone.local_repair import read_repair
from kora.standalone.report_result import (
    report_parameter_issue,
    selection_parameter_issue,
)
from kora.standalone.team_harness import TEAM_HARNESS_VERSIONS, supported_team_harness
from kora.standalone.team_local_inputs import LocalTeamRecords
from kora.standalone.team_storage import (
    TeamStorageConfigError,
    TeamStorageSettings,
    open_team_artifacts,
    read_team_storage_settings,
)
from kora.standalone.webhook_keys import webhook_keys

if TYPE_CHECKING:
    from kora.standalone.team_docker_worker import DockerWorkerConfiguration

TEAM_DOCKER_ENV: Final = "KORA_TEAM_DOCKER_CONFIG"
TEAM_WEBHOOK_ENV: Final = "KORA_TEAM_WEBHOOK_SECRETS"
TEAM_REPOSITORIES_ENV: Final = "KORA_TEAM_REPOSITORIES"
TEAM_STORE_PATCHES_ENV: Final = "KORA_TEAM_STORE_PATCHES"
TEAM_NAMESPACE_ENV: Final = "KORA_TEAM_NAMESPACE"
TEAM_ORIGIN_ENV: Final = "KORA_TEAM_HTTPS_ORIGIN"
TEAM_TLS_CERT_ENV: Final = "KORA_TEAM_TLS_CERT_FILE"
TEAM_TLS_KEY_ENV: Final = "KORA_TEAM_TLS_KEY_FILE"
TEAM_WORKER_PORT_ENV: Final = "KORA_TEAM_WORKER_PORT"
TEAM_WORKER_ID_ENV: Final = "KORA_TEAM_WORKER_ID"
TEAM_WORKER_INCARNATION_ENV: Final = "KORA_TEAM_WORKER_INCARNATION_ID"
TEAM_WORKER_DOMAIN_ENV: Final = "KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID"
TEAM_WORKER_RUNTIME_ENV: Final = "KORA_TEAM_WORKER_RUNTIME"
TEAM_WORKER_HARNESS_ENV: Final = "KORA_TEAM_WORKER_HARNESS"
TEAM_OIDC_ISSUER_ENV: Final = "KORA_TEAM_OIDC_ISSUER"
TEAM_OIDC_CLIENT_ID_ENV: Final = "KORA_TEAM_OIDC_CLIENT_ID"
TEAM_OIDC_AUTH_ENDPOINT_ENV: Final = "KORA_TEAM_OIDC_AUTH_ENDPOINT"
TEAM_OIDC_EXCHANGE_ENDPOINT_ENV: Final = "KORA_TEAM_OIDC_TOKEN_ENDPOINT"
TEAM_OIDC_PUBLIC_KEY_ENV: Final = "KORA_TEAM_OIDC_PUBLIC_KEY_FILE"
TEAM_REVIEW_REPOSITORIES_ENV: Final = "KORA_TEAM_REVIEW_REPOSITORIES"
TEAM_REPAIR_ENV: Final = "KORA_TEAM_REPAIR"
TEAM_REPAIR_LABEL_ENV: Final = "KORA_TEAM_REPAIR_LABEL"
TEAM_PUBLISHER_ENV: Final = "KORA_TEAM_REPAIR_PUBLISHER"
TEAM_GRAPH_PROTECTION_ENV: Final = "KORA_TEAM_GRAPH_PROTECTION"

DEFAULT_NAMESPACE: Final = "default"
DEFAULT_RUNTIME: Final = "local"
DEFAULT_HARNESS: Final = "codex"
EXIT_CONFIGURATION: Final = 78
EXIT_SOFTWARE: Final = 70
EXIT_INTERRUPT: Final = 130
_WORKER_NAME_ADAPTER: TypeAdapter[WorkerName] = TypeAdapter(WorkerName)
_IDENTIFIER_ADAPTER: TypeAdapter[Identifier] = TypeAdapter(Identifier)

TEAM_SERVER_REFUSED: Final = CATALOG.register(
    EventSpec(
        "team_server.refused",
        COMPONENT,
        Level.ERROR,
        "team server refused startup or shutdown",
        {"reason": FieldKind.STRING},
    )
)
TEAM_SERVER_STARTED: Final = CATALOG.register(
    EventSpec(
        "team_server.started",
        COMPONENT,
        Level.INFO,
        "team server started",
        {"port": FieldKind.INTEGER, "worker_listener": FieldKind.BOOLEAN},
    )
)
PATCH_CLEANUP_DEFERRED: Final = CATALOG.register(
    EventSpec(
        "team_server.patch_cleanup_deferred",
        COMPONENT,
        Level.WARNING,
        "team patch cleanup deferred",
        {},
    )
)
TEAM_SERVER_STOPPED: Final = CATALOG.register(
    EventSpec(
        "team_server.stopped",
        COMPONENT,
        Level.INFO,
        "team server stopped",
        {},
    )
)


class TeamServerConfigError(ValueError):
    """Raised when team server configuration or prerequisites are invalid."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class TeamOidcSettings:
    """Validated OIDC provider configuration for team browser sign-in."""

    issuer: str
    client_id: str
    authorization_endpoint: str
    token_endpoint: str
    public_key_file: Path


@dataclass(frozen=True, slots=True)
class TeamWorkerBindingSettings:
    """Single-worker binding matching TeamService's single TeamExecution model."""

    worker_id: str
    incarnation_id: str
    execution_domain_id: str
    runtime: str = DEFAULT_RUNTIME
    harness: str = DEFAULT_HARNESS
    docker: "DockerWorkerConfiguration | None" = field(default=None, repr=False)

    def docker_request(self) -> TeamRequestPreparer:
        config = self.docker
        if config is None or self.runtime != "docker":
            raise TeamServerConfigError("invalid_docker_configuration")
        runtime, installation = config.runtime, config.installation
        if not supported_team_harness(self.harness) or config.harness != self.harness:
            raise TeamServerConfigError("invalid_docker_configuration")
        version = TEAM_HARNESS_VERSIONS[self.harness]
        if (
            runtime.worker_id != self.worker_id
            or runtime.incarnation_id != self.incarnation_id
            or runtime.execution_domain_id != self.execution_domain_id
            or runtime.lease_epoch != 1
            or not Path(runtime.socket_path).is_absolute()
            or not Path(runtime.state_root).is_absolute()
            or not Path(runtime.entrypoint[0]).is_absolute()
            or runtime.timeout_seconds > DEFAULT_TIMEOUT_SECONDS
            or runtime.max_response_bytes > DEFAULT_MAX_RESPONSE_BYTES
            or installation.execution_domain_id != self.execution_domain_id
            or installation.runtime.implementation_version != docker_metadata().version
            or installation.vcs.implementation_version != git_metadata().version
            or installation.harness.implementation_version != version
        ):
            raise TeamServerConfigError("invalid_docker_configuration")

        def prepare(claim: WorkerClaim) -> bytes:
            payload = prepare_docker_team_request(
                claim, installation, version=version, harness=config.harness
            ).payload
            if len(payload) > runtime.max_response_bytes // 2:
                raise AgentExecutionRefused()
            return payload

        return prepare


@dataclass(frozen=True, slots=True, repr=False)
class TeamServerSettings:
    """Validated configuration for the kora serve-team composition root."""

    database: DatabaseSettings
    namespace_name: str
    storage: TeamStorageSettings
    instance_admins: frozenset[tuple[str, str]]
    host: str
    port: int
    origin: str
    tls_cert_file: Path
    tls_key_file: Path
    worker_port: int | None = None
    oidc: TeamOidcSettings | None = None
    worker_binding: TeamWorkerBindingSettings | None = None
    review_heads: GitHeadReader | None = None
    repair: RepairPlan | None = None
    protection: ProtectionSettings | None = None
    unbound_harness: str = DEFAULT_HARNESS
    webhook_secrets: Path | None = None
    repository_grants: tuple[RepositoryGrant, ...] = ()
    review_provider: RemoteJudge | None = None
    judge_installation: JudgeInstallation | None = None
    benchmark_provider: RemoteBenchmark | None = None
    store_patches: bool = False


def _projects(environment: Mapping[str, str]) -> tuple[RepositoryGrant, ...]:
    raw = environment.get(TEAM_REPOSITORIES_ENV, environment.get("KORA_REPOSITORIES"))
    if raw is None:
        return ()
    try:
        mapping = decode_strict_json(raw.encode(), 65536, 7)
    except UnicodeError:
        raise TeamServerConfigError("invalid_repositories") from None
    if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 32:
        raise TeamServerConfigError("invalid_repositories")
    grants: list[RepositoryGrant] = []
    for name, project in mapping.items():
        if (
            not project_name(name)
            or not isinstance(project, dict)
            or (
                "path" in project
                and (
                    not isinstance(path := project["path"], str)
                    or not Path(path).is_absolute()
                    or not path.isprintable()
                )
            )
        ):
            raise TeamServerConfigError("invalid_repositories")
        try:
            raw_commands = decode_strict_json(
                environment.get("KORA_TEAM_COMMANDS", "{}").encode(), 65536, 6
            )
            if not isinstance(raw_commands, dict):
                raise ValueError()
            grants.append(
                repository_grant(
                    name, project, team=True, profiles=command_profiles(raw_commands)
                )
            )
        except (UnicodeError, ValueError):
            raise TeamServerConfigError("invalid_repositories") from None
    return tuple(grants)


def _webhook_secrets(
    environment: Mapping[str, str], oidc: TeamOidcSettings | None
) -> Path | None:
    raw = environment.get(TEAM_WEBHOOK_ENV)
    if raw is None:
        return None
    if oidc is None:
        raise TeamServerConfigError("webhooks_require_oidc")
    try:
        webhook_keys(Path(raw))
    except ServingFailure:
        raise TeamServerConfigError("invalid_webhook_secrets") from None
    return Path(raw)


def _review_heads(
    environment: Mapping[str, str],
    oidc: TeamOidcSettings | None,
    worker: TeamWorkerBindingSettings | None,
) -> tuple[GitHeadReader | None, RepairPlan | None]:
    raw = environment.get(TEAM_REVIEW_REPOSITORIES_ENV)
    repair = environment.get(TEAM_REPAIR_ENV)
    publication = environment.get(TEAM_PUBLISHER_ENV)
    label = environment.get(TEAM_REPAIR_LABEL_ENV)
    if label is not None and (repair is None or TEAM_WEBHOOK_ENV not in environment):
        raise TeamServerConfigError("invalid_repair_configuration")
    if publication is not None and repair is None:
        raise TeamServerConfigError("invalid_repair_configuration")
    if repair is not None and (
        raw is None
        or worker is None
        or worker.runtime != "docker"
        or worker.docker is None
        or worker.harness != "codex"
    ):
        raise TeamServerConfigError("invalid_repair_configuration")
    if raw is None:
        return None, None
    if oidc is None:
        raise TeamServerConfigError("review_requires_oidc")
    try:
        document = decode_strict_json(raw.encode("utf-8"), 65_536, 1)
    except UnicodeEncodeError:
        raise TeamServerConfigError("invalid_review_repositories") from None
    if not isinstance(document, dict) or not 1 <= len(document) <= 64:
        raise TeamServerConfigError("invalid_review_repositories")
    paths: dict[str, str] = {}
    for name, path in document.items():
        if (
            len(name) > 255
            or not all(
                re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", part)
                for part in name.split("/")
            )
            or not isinstance(path, str)
            or len(path) > 4096
        ):
            raise TeamServerConfigError("invalid_review_repositories")
        paths[name] = path
    search = os.get_exec_path(environment)
    try:
        heads = GitHeadReader.for_repositories(paths, search)
    except KoraProtocolError:
        raise TeamServerConfigError("invalid_review_repositories") from None
    if repair is None:
        return heads, None
    try:
        return heads, read_repair(
            repair, paths, search, publication=publication, label=label
        )
    except (OSError, ValueError):
        raise TeamServerConfigError("invalid_repair_configuration") from None


def _validate_host(host: str) -> str:
    if not host or not host.isascii() or not host.isprintable():
        raise TeamServerConfigError("invalid_host")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise TeamServerConfigError("invalid_host") from None
    if not isinstance(address, ipaddress.IPv4Address):
        raise TeamServerConfigError("invalid_host")
    return str(address)


def _validate_https_origin(origin: str) -> str:
    if (
        not origin
        or len(origin) > 2048
        or not origin.isascii()
        or not origin.isprintable()
        or any(char in origin for char in "?#\\ ")
    ):
        raise TeamServerConfigError("invalid_origin")
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        raise TeamServerConfigError("invalid_origin") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or port == 0
        or parsed.netloc.endswith(":")
    ):
        raise TeamServerConfigError("invalid_origin")
    normalized = f"https://{parsed.netloc}"
    if origin != normalized:
        raise TeamServerConfigError("invalid_origin")
    return normalized


def _validate_port(value: int, reason: str) -> int:
    if type(value) is not int or not 0 <= value <= 65535:
        raise TeamServerConfigError(reason)
    return value


def _parse_worker_port(
    environment: Mapping[str, str], override: int | None
) -> int | None:
    if override is not None:
        return _validate_port(override, "invalid_worker_port")
    raw = environment.get(TEAM_WORKER_PORT_ENV)
    if raw is None or raw == "":
        return None
    if not raw.isascii() or not raw.isdecimal():
        raise TeamServerConfigError("invalid_worker_port")
    return _validate_port(int(raw), "invalid_worker_port")


def _validate_https_url(value: str, reason: str) -> str:
    if (
        not value
        or len(value) > 2048
        or not value.startswith("https://")
        or not value.isascii()
        or not value.isprintable()
        or any(char in value for char in "?#\\ ")
    ):
        raise TeamServerConfigError(reason)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise TeamServerConfigError(reason) from None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
        or parsed.netloc.endswith(":")
    ):
        raise TeamServerConfigError(reason)
    return value


def _read_oidc_settings(environment: Mapping[str, str]) -> TeamOidcSettings | None:
    keys = (
        TEAM_OIDC_ISSUER_ENV,
        TEAM_OIDC_CLIENT_ID_ENV,
        TEAM_OIDC_AUTH_ENDPOINT_ENV,
        TEAM_OIDC_EXCHANGE_ENDPOINT_ENV,
        TEAM_OIDC_PUBLIC_KEY_ENV,
    )
    if not any(key in environment for key in keys):
        return None
    issuer = environment.get(TEAM_OIDC_ISSUER_ENV, "")
    client_id = environment.get(TEAM_OIDC_CLIENT_ID_ENV, "")
    auth_endpoint = environment.get(TEAM_OIDC_AUTH_ENDPOINT_ENV, "")
    token_endpoint = environment.get(TEAM_OIDC_EXCHANGE_ENDPOINT_ENV, "")
    key_path_raw = environment.get(TEAM_OIDC_PUBLIC_KEY_ENV, "")
    if not all((issuer, client_id, auth_endpoint, token_endpoint, key_path_raw)):
        raise TeamServerConfigError("incomplete_oidc_configuration")
    if not client_id.isascii() or not client_id.isprintable() or len(client_id) > 255:
        raise TeamServerConfigError("invalid_oidc_client_id")
    key_file = Path(key_path_raw)
    if not key_file.is_absolute() or not key_file.is_file():
        raise TeamServerConfigError("invalid_oidc_public_key")
    return TeamOidcSettings(
        issuer=_validate_https_url(issuer, "invalid_oidc_issuer"),
        client_id=client_id,
        authorization_endpoint=_validate_https_url(
            auth_endpoint, "invalid_oidc_auth_endpoint"
        ),
        token_endpoint=_validate_https_url(
            token_endpoint, "invalid_oidc_token_endpoint"
        ),
        public_key_file=key_file,
    )


def _read_worker_binding(
    environment: Mapping[str, str],
    harness: str,
) -> TeamWorkerBindingSettings | None:
    required_keys = (
        TEAM_WORKER_ID_ENV,
        TEAM_WORKER_INCARNATION_ENV,
        TEAM_WORKER_DOMAIN_ENV,
    )
    if not any(
        key in environment
        for key in (*required_keys, TEAM_WORKER_RUNTIME_ENV, TEAM_DOCKER_ENV)
    ):
        return None
    raw_worker_id = environment.get(TEAM_WORKER_ID_ENV, "")
    incarnation_id = environment.get(TEAM_WORKER_INCARNATION_ENV, "")
    domain_id = environment.get(TEAM_WORKER_DOMAIN_ENV, "")
    if not all((raw_worker_id, incarnation_id, domain_id)):
        raise TeamServerConfigError("incomplete_worker_binding")
    try:
        worker_id = _WORKER_NAME_ADAPTER.validate_python(raw_worker_id)
    except ValidationError:
        raise TeamServerConfigError("invalid_worker_id") from None
    try:
        checked_incarnation = _IDENTIFIER_ADAPTER.validate_python(incarnation_id)
    except ValidationError:
        raise TeamServerConfigError("invalid_worker_incarnation_id") from None
    try:
        checked_domain = _IDENTIFIER_ADAPTER.validate_python(domain_id)
    except ValidationError:
        raise TeamServerConfigError("invalid_worker_execution_domain_id") from None
    path = environment.get(TEAM_DOCKER_ENV)
    runtime = environment.get(
        TEAM_WORKER_RUNTIME_ENV, "docker" if path is not None else DEFAULT_RUNTIME
    )
    docker = None
    if path is not None:
        from kora.standalone.team_docker_worker import read_docker_config

        if runtime != "docker" or not Path(path).is_absolute():
            raise TeamServerConfigError("invalid_docker_configuration")
        try:
            docker = read_docker_config(Path(path))
        except (OSError, ValueError, OverflowError):
            raise TeamServerConfigError("invalid_docker_configuration") from None
    elif runtime != DEFAULT_RUNTIME:
        raise TeamServerConfigError("unsupported_worker_runtime")
    binding = TeamWorkerBindingSettings(
        worker_id=worker_id,
        incarnation_id=checked_incarnation,
        execution_domain_id=checked_domain,
        runtime=runtime,
        harness=harness,
        docker=docker,
    )
    if docker is not None:
        binding.docker_request()
    return binding


def read_team_server_settings(
    environment: Mapping[str, str],
    *,
    host: str = LOOPBACK,
    port: int = 8443,
    worker_port: int | None = None,
    namespace: str | None = None,
) -> TeamServerSettings:
    """Validate kora serve-team settings from environment and CLI options."""
    checked_host = _validate_host(host)
    checked_port = _validate_port(port, "invalid_port")
    checked_worker_port = _parse_worker_port(environment, worker_port)
    if (
        checked_worker_port is not None
        and checked_port != 0
        and checked_worker_port == checked_port
    ):
        raise TeamServerConfigError("conflicting_worker_port")

    raw_ns = (
        namespace
        if namespace is not None
        else environment.get(TEAM_NAMESPACE_ENV, DEFAULT_NAMESPACE)
    )
    try:
        namespace_name = validate_namespace_name(raw_ns)
    except TeamBootstrapInputError:
        raise TeamServerConfigError("invalid_namespace") from None

    try:
        database = read_database_settings(environment)
    except DatabaseConfigurationError:
        raise TeamServerConfigError("invalid_database_configuration") from None

    try:
        storage = read_team_storage_settings(environment)
    except TeamStorageConfigError as error:
        raise TeamServerConfigError(error.reason) from None

    try:
        instance_admins = parse_instance_admins(environment.get(INSTANCE_ADMIN_ENV))
    except ValueError:
        raise TeamServerConfigError("invalid_instance_admin_configuration") from None

    raw_origin = environment.get(TEAM_ORIGIN_ENV, "")
    origin = _validate_https_origin(raw_origin)

    raw_cert = environment.get(TEAM_TLS_CERT_ENV, "")
    raw_key = environment.get(TEAM_TLS_KEY_ENV, "")
    if not raw_cert or not raw_key:
        raise TeamServerConfigError("missing_tls_configuration")
    cert_file = Path(raw_cert)
    key_file = Path(raw_key)
    if not cert_file.is_file() or not key_file.is_file():
        raise TeamServerConfigError("invalid_tls_files")

    oidc = _read_oidc_settings(environment)
    harness = environment.get(TEAM_WORKER_HARNESS_ENV, DEFAULT_HARNESS)
    if not supported_team_harness(harness):
        raise TeamServerConfigError("unsupported_worker_harness")
    worker_binding = _read_worker_binding(environment, harness)
    patches = environment.get(TEAM_STORE_PATCHES_ENV, "0")
    if patches not in ("0", "1"):
        raise TeamServerConfigError("invalid_patch_storage")
    try:
        protection = parse_protection(environment.get(TEAM_GRAPH_PROTECTION_ENV))
    except ValueError:
        raise TeamServerConfigError("invalid_graph_protection") from None

    try:
        review_provider = configured_judge(environment)
        judge_installation = configured_installation(environment)
    except ValueError:
        raise TeamServerConfigError("invalid_review_judge") from None
    try:
        benchmark_provider = configured_benchmark(environment)
    except ValueError:
        raise TeamServerConfigError("invalid_benchmark_provider") from None
    heads, repair = _review_heads(environment, oidc, worker_binding)
    return TeamServerSettings(
        database=database,
        namespace_name=namespace_name,
        storage=storage,
        instance_admins=instance_admins,
        host=checked_host,
        port=checked_port,
        origin=origin,
        tls_cert_file=cert_file,
        tls_key_file=key_file,
        worker_port=checked_worker_port,
        oidc=oidc,
        worker_binding=worker_binding,
        store_patches=patches == "1",
        unbound_harness=harness,
        webhook_secrets=_webhook_secrets(environment, oidc),
        repository_grants=_projects(environment),
        review_heads=heads,
        review_provider=review_provider,
        judge_installation=judge_installation,
        benchmark_provider=benchmark_provider,
        repair=repair,
        protection=protection,
    )


def _refuse_encrypted_key() -> str:
    raise TeamServerConfigError("encrypted_tls_key")


def build_team_tls_context(settings: TeamServerSettings) -> ssl.SSLContext:
    """Create a strict TLS 1.2+ server SSLContext from configured cert and key files."""
    try:
        if not settings.tls_cert_file.is_file() or not settings.tls_key_file.is_file():
            raise TeamServerConfigError("invalid_tls_files")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(
            settings.tls_cert_file,
            settings.tls_key_file,
            password=_refuse_encrypted_key,
        )
    except TeamServerConfigError:
        raise
    except (OSError, ValueError, ssl.SSLError):
        raise TeamServerConfigError("invalid_tls_certificate") from None
    return context


def _load_team_routes(
    settings: TeamServerSettings,
    database: Database,
    clock: Clock,
    transport: httpx.AsyncClient,
) -> TeamRoutes:
    oidc = settings.oidc
    if oidc is None:
        raise TeamServerConfigError("missing_oidc_configuration")
    try:
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        from kora.plugins.authentication.oidc_identity import OidcClient
        from kora.standalone.team_authentication import team_routes
    except ImportError:
        raise TeamServerConfigError("team_extra_unavailable") from None
    try:
        raw_key = oidc.public_key_file.read_bytes()
        loaded_key = load_pem_public_key(raw_key)
    except (OSError, ValueError):
        raise TeamServerConfigError("invalid_oidc_public_key") from None
    if not isinstance(loaded_key, RSAPublicKey):
        raise TeamServerConfigError("invalid_oidc_public_key")
    try:
        assets = load_console_assets(Path(__file__).parents[1] / "api" / "static")
    except ConsoleAssetError:
        raise TeamServerConfigError("console_assets_unavailable") from None
    try:
        client = OidcClient(
            issuer=oidc.issuer,
            client_id=oidc.client_id,
            authorization_endpoint=oidc.authorization_endpoint,
            token_endpoint=oidc.token_endpoint,
            redirect_uri=settings.origin + RouteName.OIDC_CALLBACK.value,
            signing_key=loaded_key,
        )
    except ValueError:
        raise TeamServerConfigError("invalid_oidc_configuration") from None
    return team_routes(settings.origin, assets, database, clock, client, transport)


class TeamServerController:
    """Owns the team server's single TeamExecution lifecycle and shutdown state."""

    def __init__(
        self,
        database: Database,
        namespace_id: str,
        binding: TeamWorkerBindingSettings,
        clock: Clock,
    ) -> None:
        self.database = database
        self.namespace_id = namespace_id
        self.binding = binding
        self.clock = clock
        self.stop_event = asyncio.Event()
        self.active = False

    def confirmed(self) -> bool:
        """Return True only while the server is active and not draining."""
        return self.active and not self.stop_event.is_set()

    async def current_registration(
        self, connection: AsyncConnection, lock: bool
    ) -> bool:
        """Verify worker authority and registration, locking on PostgreSQL writes."""
        return await team_worker_authority_current(
            connection,
            self.database.dialect,
            self.binding.worker_id,
            self.namespace_id,
            self.binding.runtime,
            self.binding.incarnation_id,
            self.binding.execution_domain_id,
            self.clock.now(),
            lock=lock,
        )

    def execution(self) -> TeamExecution:
        """Construct the single TeamExecution bound to this server controller."""
        return TeamExecution(
            harness=self.binding.harness,
            runtime=self.binding.runtime,
            worker_id=self.binding.worker_id,
            incarnation_id=self.binding.incarnation_id,
            execution_domain_id=self.binding.execution_domain_id,
            confirmed=self.confirmed,
            namespace_id=self.namespace_id,
            current_registration=self.current_registration,
            docker_image_digest=validate_image_ref(self.binding.docker.runtime.image)[1]
            if self.binding.docker is not None
            else None,
        )

    def activate(self) -> None:
        """Mark the server ready to confirm execution checks."""
        if not self.stop_event.is_set():
            self.active = True

    def drain(self) -> None:
        """Immediately revoke execution confirmation before closing listeners."""
        self.active = False
        self.stop_event.set()

    def drain_from_signal(self, loop: asyncio.AbstractEventLoop) -> None:
        """Revoke confirmation immediately from a signal handler thread-safely."""
        self.active = False
        loop.call_soon_threadsafe(self.stop_event.set)


@dataclass(frozen=True, slots=True)
class TeamServerApps:
    """Built ASGI applications and lifecycle hooks for kora serve-team."""

    primary: ApiExchange
    worker: ApiExchange | None
    controller: TeamServerController | None
    scheduler: Scheduler | None
    namespace_id: str
    deployment: GraphServices | None = None


async def verify_team_database(database: Database, namespace_name: str) -> str:
    """Verify schema head, team tables, absence of personal state, and namespace."""
    try:
        if (
            database.dialect is Dialect.SQLITE
            and not database.settings.sqlite_path.is_file()
        ):
            raise TeamServerConfigError("database_unprepared")
        if not await database_is_at_head(database):
            raise TeamServerConfigError("database_migrations_pending")
        async with database.read_snapshot() as reader:
            if not await team_authorization_available(reader):
                raise TeamServerConfigError("team_schema_unavailable")
            if await has_personal_authority(reader):
                raise TeamServerConfigError("personal_authority_present")
            row = await namespace_by_name(reader, namespace_name)
    except TeamServerConfigError:
        raise
    except (
        DatabaseSnapshotRejected,
        DatabaseWriterRejected,
        SQLAlchemyError,
        OSError,
        ValueError,
    ):
        raise TeamServerConfigError("database_unavailable") from None
    if row is None:
        raise TeamServerConfigError("namespace_not_bootstrapped")
    return row.id


def build_team_server_apps(
    settings: TeamServerSettings,
    database: Database,
    namespace_id: str,
    artifacts: AgentArtifacts,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    preparer: DeploymentPreparer,
    *,
    team: TeamRoutes | None = None,
    prepare_request: TeamRequestPreparer | None = None,
    store: WorkerAgentStore | None = None,
) -> TeamServerApps:
    """Compose the team server ASGI applications around one TeamExecution binding."""
    profile = installed_worker_profile("2000", heartbeat=True)
    if profile is None:
        raise TeamServerConfigError("worker_profile_unavailable")
    identifiers = IdentifierGenerator(clock.now)
    binding = settings.worker_binding
    runtime = binding.runtime if binding is not None else DEFAULT_RUNTIME
    if settings.repair is not None and (
        team is None
        or settings.review_heads is None
        or (settings.repair.label is not None and settings.webhook_secrets is None)
        or binding is None
        or binding.docker is None
        or runtime != "docker"
        or binding.harness != "codex"
    ):
        raise TeamServerConfigError("invalid_repair_configuration")
    if binding is not None and binding.docker is not None:
        if team is not None and settings.worker_port is None:
            raise TeamServerConfigError("worker_application_unavailable")
        prepare_request = binding.docker_request()
        capabilities = binding.docker.runtime.capabilities()
    elif runtime == DEFAULT_RUNTIME:
        capabilities = LocalRuntimeConfiguration(state_root=None).capabilities()
    else:
        raise TeamServerConfigError("unsupported_worker_runtime")
    local_team = runtime == DEFAULT_RUNTIME and prepare_request is None
    records = AgentRecords(
        database,
        artifacts,
        clock,
        identifiers,
        namespace_id,
        local_team,
        projects=settings.repository_grants if local_team else (),
    )
    runtimes = {runtime: capabilities}
    limits = profile.limits
    harness = binding.harness if binding is not None else settings.unbound_harness
    if not supported_team_harness(harness):
        raise TeamServerConfigError("unsupported_worker_harness")
    selection = replace(
        deployment_selection(harness, capabilities),
        team_agent=True,
        local_team=local_team,
        repository_grants=settings.repository_grants if local_team else (),
        report_parameter_issue=report_parameter_issue if local_team else None,
        selection_parameter_issue=selection_parameter_issue if local_team else None,
        runtime_name=runtime,
    )

    controller: TeamServerController | None = None
    execution: TeamExecution | None = None
    agent_execution: AgentExecution | None = None
    worker_agent: WorkerAgentHttpRoute | None = None
    scheduler: Scheduler | None = None
    service_auth = StaticTokenAuthenticator({}, database)

    if settings.worker_binding is not None:
        controller = TeamServerController(
            database, namespace_id, settings.worker_binding, clock
        )
        execution = replace(
            controller.execution(),
            local_team=local_team,
            repository_grants=selection.repository_grants,
            store_patches=local_team and settings.store_patches,
            repair=settings.repair,
        )
        agent_execution = AgentExecution(
            database, clock, identifiers, limits, records, team=execution
        )
        local = None
        if local_team:

            def provider(version: str) -> FirstAgentProvider:
                return FirstAgentProvider(
                    selection_id=identifiers.new(),
                    selection_revision=1,
                    implementation_version=version,
                )

            installation = FirstAgentInstallation(
                execution_domain_id=execution.execution_domain_id,
                runtime=provider("1"),
                vcs=provider(git_metadata().version),
                harness=provider(TEAM_HARNESS_VERSIONS[harness]),
            )
            local = LocalTeamRecords(
                records,
                installation,
                harness,
                selection.repository_grants,
            )
        worker_agent = WorkerAgentHttpRoute(
            database=database,
            authenticator=service_auth,
            execution=agent_execution,
            store=records.storage if store is None else store,
            prepare_request=prepare_request,
            local=local,
            runtimes=runtimes,
            limits=limits,
            clock=clock,
            diagnostics=diagnostics,
        )
        admission = installed_root_admission(
            database,
            limits,
            clock.now,
            identifiers,
            selection,
            capabilities,
        )
        scheduler = bounded_claim_scheduler(
            admission,
            read_seconds=limits.read_seconds,
            team=execution,
            read_output=records.read_branch_output if local_team else None,
            closure_limits=(limits.history, limits.worker_bytes)
            if local_team
            else None,
        )

    deployment = GraphServices(database, preparer, selection, identifiers, execution)
    if scheduler is not None and execution is not None:
        scheduler.triggers = WeeklyRunner(deployment, clock).tick

    worker_app: ApiExchange | None = None
    if settings.worker_port is not None or team is None:
        worker_claims = (
            WorkerClaimsRoute(
                WorkerClaimPoll(
                    database,
                    runtimes,
                    clock,
                    limits,
                    profile.uncertainty,
                    identifiers=identifiers,
                    team=execution,
                    subgraphs=local_team,
                )
            )
            if execution is not None
            else None
        )
        worker_app = create_application(
            service_auth,
            diagnostics,
            clock,
            identifiers.new,
            worker_registration=WorkerRegistrationRoute(
                database, runtimes, clock, diagnostics
            ),
            worker_claims=worker_claims,
            worker_history=WorkerHistoryRoute(
                database,
                limits.history,
                clock,
                worker_bytes=limits.worker_bytes,
                read_timeout=limits.read_seconds,
            )
            if runtime == "docker"
            else None,
            worker_heartbeat=WorkerHeartbeatRoute(
                database,
                limits.history,
                limits.expiry,
                clock,
                identifiers,
                worker_bytes=limits.worker_bytes,
                read_timeout=limits.read_seconds,
                lock_timeout_ms=1000,
                docker_team=execution if runtime == "docker" else None,
                local_team=local_team,
            ),
            worker_usage=WorkerUsageRoute(
                database,
                READ,
                clock,
                identifiers,
                lock_timeout_ms=1000,
                personal_subgraphs=local_team,
            ),
            worker_agent=worker_agent,
            admission_initialization=AdmissionInitialization(
                database, clock, identifiers.new
            ),
            single_claim=worker_claims is not None,
        )

    if team is None:
        if worker_app is None:
            raise TeamServerConfigError("worker_application_unavailable")
        return TeamServerApps(
            primary=worker_app,
            worker=None,
            controller=controller,
            scheduler=scheduler,
            namespace_id=namespace_id,
        )

    bound_inbox = None
    if settings.review_heads is not None:
        bound_inbox = BoundInboxRoutes(
            database,
            clock,
            identifiers,
            limits,
            vcs=settings.review_heads,
            vcs_context=lambda: ProtocolContext(
                namespace_id=namespace_id,
                run_id=None,
                attempt_id=None,
                logger=diagnostics.logger("vcs.git"),
                secrets=None,
                secret_admission=None,
                request_digest=None,
                deadline=None,
                clock=clock,
                activity=NoActivity(),
            ),
            namespace_id=namespace_id,
        )

    primary = create_application(
        team.authenticator,
        diagnostics,
        clock,
        identifiers.new,
        deployment,
        webhook_keys=webhook_keys(settings.webhook_secrets),
        run_list=RunListRoute(database, clock),
        run_cancellation=RunCancellationRoutes(
            database, identifiers, limits, local_team=local_team
        ),
        run_cost=RunCostRoute(database, clock),
        run_inputs=RunInputsRoute(database),
        attempt_trace=AttemptTraceRoute(
            database, records.trace_request, records.trace_range
        ),
        run_actions=RunActionsRoute(database, clock),
        run_patches=RunPatchesRoute(database),
        run_events=RunEventRoute(database, clock),
        review_provider=settings.review_provider,
        judge_installation=settings.judge_installation,
        benchmark_provider=settings.benchmark_provider,
        run_result=RunResultRoute(database, records.read, records.read_step),
        run_artifacts=RunArtifactsRoute(database, clock),
        artifact_detail=ArtifactDetailRoute(database, clock),
        artifact_lineage=ArtifactLineageRoute(database, clock),
        team=team,
        protection=settings.protection,
        bound_inbox=bound_inbox,
        inbox=InboxRoutes(
            team.console,
            namespace_id,
            records.review,
            identifiers,
            limits,
        ),
        team_admin=TeamAdminRoutes(
            database=database,
            clock=clock,
            identifiers=identifiers,
            instance_admins=settings.instance_admins,
        ),
        worker_agent=worker_agent if runtime == DEFAULT_RUNTIME else None,
    )
    return TeamServerApps(
        primary=primary,
        worker=worker_app,
        controller=controller,
        scheduler=scheduler,
        namespace_id=namespace_id,
        deployment=deployment,
    )


def _refuse(
    log: ComponentLogger, reason: str, code: int, stderr: Callable[[str], None]
) -> int:
    log.emit(TEAM_SERVER_REFUSED, reason=reason)
    stderr(f"kora: team server startup refused ({reason})\n")
    return code


@asynccontextmanager
async def _patch_cleanup(
    database: Database, namespace_id: str, clock: Clock, log: ComponentLogger
) -> AsyncGenerator[None]:
    stopping = asyncio.Event()

    async def sweep() -> None:
        deadline = asyncio.get_running_loop().time() + 5
        try:
            async with asyncio.timeout_at(deadline):
                async with database.read_snapshot(deadline=deadline) as reader:
                    if not await patches_due(reader, namespace_id, clock.now()):
                        return
                async with database.transaction(admission_deadline=deadline) as writer:
                    await expire_patches(writer, namespace_id, clock.now())
        except (
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            ValueError,
            TimeoutError,
            *WRITER_ENTRY_NATIVE_ERRORS,
        ):
            log.emit(PATCH_CLEANUP_DEFERRED)

    async def repeat() -> None:
        while not stopping.is_set():
            try:
                await asyncio.wait_for(stopping.wait(), 5)
            except TimeoutError:
                if not stopping.is_set():
                    await sweep()

    await sweep()
    task = asyncio.create_task(repeat())
    try:
        yield
    finally:
        stopping.set()
        await complete(task)


@asynccontextmanager
async def open_team_server(
    settings: TeamServerSettings,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    preparer: DeploymentPreparer,
    *,
    team_factory: Callable[[Database, httpx.AsyncClient], TeamRoutes] | None = None,
    prepare_request: TeamRequestPreparer | None = None,
    store: WorkerAgentStore | None = None,
) -> AsyncGenerator[tuple[TeamServerApps, ssl.SSLContext]]:
    """Open verified database, storage, TLS context, and ASGI apps for serve-team."""
    tls_context = build_team_tls_context(settings)
    database = Database(settings.database)
    try:
        namespace_id = await verify_team_database(database, settings.namespace_name)
        with ExitStack() as secret_stack:
            artifacts = open_team_artifacts(
                settings.storage, namespace_id, diagnostics, secret_stack
            )
            async with AsyncExitStack() as async_stack:
                await async_stack.enter_async_context(preparer)
                team: TeamRoutes | None = None
                if team_factory is not None:
                    transport = await async_stack.enter_async_context(
                        httpx.AsyncClient(trust_env=False, follow_redirects=False)
                    )
                    team = team_factory(database, transport)
                elif settings.oidc is not None:
                    transport = await async_stack.enter_async_context(
                        httpx.AsyncClient(trust_env=False, follow_redirects=False)
                    )
                    team = _load_team_routes(settings, database, clock, transport)
                apps = build_team_server_apps(
                    settings,
                    database,
                    namespace_id,
                    artifacts,
                    clock,
                    diagnostics,
                    preparer,
                    team=team,
                    prepare_request=prepare_request,
                    store=store,
                )
                if settings.protection is not None:
                    if apps.deployment is None:
                        raise TeamServerConfigError("protection_requires_team")
                    try:
                        await configure_protection(
                            apps.deployment,
                            clock,
                            settings.namespace_name,
                            namespace_id,
                            settings.protection,
                        )
                    except (
                        ValueError,
                        DatabaseSnapshotRejected,
                        DatabaseWriterRejected,
                        LockError,
                        SQLAlchemyError,
                    ):
                        raise TeamServerConfigError(
                            "graph_protection_refused"
                        ) from None
                async with _patch_cleanup(
                    database, namespace_id, clock, diagnostics.logger(COMPONENT)
                ):
                    yield apps, tls_context
    finally:
        await database.close()


def _signal_exit_code(signals: ServingSignals) -> int:
    return EXIT_INTERRUPT if signals.received == signal.SIGINT else 0


def _serving_failure_reasons(errors: ExceptionGroup[ServingFailure]) -> list[str]:
    reasons: set[str] = set()
    pending: list[ExceptionGroup[ServingFailure]] = [errors]
    while pending:
        current = pending.pop()
        for item in current.exceptions:
            if isinstance(item, ServingFailure):
                reasons.add(item.reason.value)
            else:
                pending.append(item)
    return sorted(reasons)


async def serve_team_async(
    settings: TeamServerSettings,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    log: ComponentLogger,
    preparer: DeploymentPreparer,
    signals: ServingSignals,
    *,
    team_factory: Callable[[Database, httpx.AsyncClient], TeamRoutes] | None = None,
    prepare_request: TeamRequestPreparer | None = None,
) -> int:
    failure_reasons: list[str] = []
    try:
        async with open_team_server(
            settings,
            clock,
            diagnostics,
            preparer,
            team_factory=team_factory,
            prepare_request=prepare_request,
        ) as (apps, tls_context):
            if signals.received is not None:
                return _signal_exit_code(signals)
            primary_server = ApiServer(
                apps.primary,
                settings.port,
                log,
                worker_startup=apps.scheduler is not None,
                scheduler=apps.scheduler,
                tls_context=tls_context,
                host=settings.host,
            )
            worker_server = (
                ApiServer(
                    apps.worker,
                    settings.worker_port,
                    log,
                    tls_context=tls_context,
                    host=settings.host,
                )
                if apps.worker is not None and settings.worker_port is not None
                else None
            )
            signals.server = primary_server
            loop = asyncio.get_running_loop()

            def on_signal_stop() -> None:
                if apps.controller is not None:
                    apps.controller.drain_from_signal(loop)
                if apps.scheduler is not None:
                    loop.call_soon_threadsafe(apps.scheduler.stop)
                if worker_server is not None:
                    worker_server.should_exit = True

            signals.on_stop = on_signal_stop
            if apps.controller is not None:
                apps.controller.activate()
            log.emit(
                TEAM_SERVER_STARTED,
                port=settings.port,
                worker_listener=worker_server is not None,
            )
            try:
                if worker_server is None:
                    await primary_server.serve()
                else:
                    async with asyncio.TaskGroup() as group:
                        primary_task = group.create_task(primary_server.serve())
                        worker_task = group.create_task(worker_server.serve())

                        def stop_peer(_task: asyncio.Task[None]) -> None:
                            if apps.controller is not None:
                                apps.controller.drain()
                            primary_server.should_exit = True
                            worker_server.should_exit = True

                        primary_task.add_done_callback(stop_peer)
                        worker_task.add_done_callback(stop_peer)
            finally:
                signals.on_stop = None
                if apps.controller is not None:
                    apps.controller.drain()
                if worker_server is not None:
                    await worker_server.drain()
                await primary_server.drain()
            if primary_server.listener_failed or (
                worker_server is not None and worker_server.listener_failed
            ):
                return EXIT_SOFTWARE
    except* ServingFailure as errors:
        failure_reasons.extend(_serving_failure_reasons(errors))
    if failure_reasons:
        for reason in failure_reasons:
            log.emit(TEAM_SERVER_REFUSED, reason=reason)
        return EXIT_SOFTWARE
    log.emit(TEAM_SERVER_STOPPED)
    return _signal_exit_code(signals)


def serve_team(
    environment: Mapping[str, str],
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    preparer: DeploymentPreparer,
    stderr: Callable[[str], None],
    *,
    host: str = LOOPBACK,
    port: int = 8443,
    worker_port: int | None = None,
    namespace: str | None = None,
    prepare_request: TeamRequestPreparer | None = None,
) -> int:
    """Validate configuration and run the TLS-enforcing team server."""
    log = diagnostics.logger(COMPONENT)
    try:
        settings = read_team_server_settings(
            environment,
            host=host,
            port=port,
            worker_port=worker_port,
            namespace=namespace,
        )
        build_team_tls_context(settings)
    except TeamServerConfigError as error:
        return _refuse(log, error.reason, EXIT_CONFIGURATION, stderr)

    signals = ServingSignals()
    try:
        with (
            own_server_logs(),
            signals.own(),
            asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner,
            own_signal_wakeup(runner.get_loop())
            if settings.worker_binding is not None
            else nullcontext(),
        ):
            return runner.run(
                serve_team_async(
                    settings,
                    clock,
                    diagnostics,
                    log,
                    preparer,
                    signals,
                    prepare_request=prepare_request,
                )
            )
    except TeamServerConfigError as error:
        return _refuse(log, error.reason, EXIT_CONFIGURATION, stderr)
