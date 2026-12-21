import math
import re
import secrets
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Final, Literal, Never, cast

from pydantic import (
    AfterValidator,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
)

from kora.ir import VcsRef
from kora.ir.json import JsonObject, JsonObjectField, parse_json_object
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.plugins.runtime.docker.engine import (
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    DockerEngine,
    EngineClient,
    EngineError,
    validate_container_id,
)
from kora.plugins.runtime.docker.registry import (
    BindingKey,
    BindingRecord,
    BindingRegistry,
    BindingState,
    RegistryError,
    TerminationEvidence,
)
from kora.plugins.runtime.docker.spec import (
    MAX_MEMORY_BYTES,
    MAX_PIDS_LIMIT,
    MIN_MEMORY_BYTES,
    CandidateSpec,
    SpecValidationError,
    build_labels,
    compute_labels_digest,
    validate_digest,
    validate_image_ref,
    validate_non_root_user,
)
from kora.plugins.runtime.docker.verifier import (
    DEFAULT_CGROUP_ROOT,
    VerificationError,
    cgroup_v2_absent,
    cleanup_verified_container,
    parse_rfc3339,
    resolve_ambiguous_create,
    verify_container_identity,
    verify_hardened_config,
    verify_termination,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import NANOSECONDS_PER_SECOND, remaining_ns
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import (
    ContainerLabels,
    ContainerTerminationEvidence,
    DispatcherQuiescence,
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.history import (
    GrantHistoryPage,
    GrantHistoryProgress,
    GrantHistorySnapshot,
    RecoveryPage,
    RecoveryProgress,
    RecoveryRead,
)
from kora.protocols.identity import Count, GrantBinding, Handle, Identifier
from kora.protocols.runtime import (
    MAX_EXIT_CODE,
    MIN_EXIT_CODE,
    AdoptedSession,
    CommandObservation,
    Liveness,
    PublicationAuthorization,
    RawEvent,
    RuntimeCapabilities,
    RuntimePhase,
    RuntimeStatus,
    SessionObservation,
    TransferItem,
    Workload,
)
from kora.protocols.vcs import WorkspaceTarget, printable_path

RUNTIME_NAME: Final[str] = "docker"
MAX_PATH_LENGTH: Final[int] = 4052
ZERO_TIMESTAMP: Final[str] = "0001-01-01T00:00:00Z"
_TRANSIENT_ENGINE_ERRORS: Final = frozenset({"timeout", "transport_error"})
_CONTAINER_LABEL_VALUE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
)

COMPONENT: Final[str] = CATALOG.register_component("runtime.docker")

CONTAINER_LIFECYCLE: Final[EventSpec] = CATALOG.register(
    EventSpec(
        name="runtime.docker.lifecycle",
        component=COMPONENT,
        level=Level.INFO,
        message="a Docker runtime lifecycle operation completed",
        fields={
            "operation": FieldKind.STRING,
            "outcome": FieldKind.STRING,
        },
    )
)

OPERATION_REFUSED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        name="runtime.docker.operation_refused",
        component=COMPONENT,
        level=Level.WARNING,
        message="a Docker runtime operation was refused",
        fields={
            "operation": FieldKind.STRING,
            "code": FieldKind.STRING,
        },
    )
)

HostPath = Annotated[
    StrictStr,
    Field(min_length=1, max_length=MAX_PATH_LENGTH),
    AfterValidator(printable_path),
]


def _validate_label_id(value: str) -> str:
    if _CONTAINER_LABEL_VALUE.fullmatch(value) is None:
        raise ValueError("value must match container label constraints")
    return value


def _validate_image(value: str) -> str:
    validate_image_ref(value)
    return value


def _validate_user(value: str) -> str:
    validate_non_root_user(value)
    return value


def _validate_entrypoint(value: tuple[str, ...]) -> tuple[str, ...]:
    if not value or not value[0] or any("\x00" in item for item in value):
        raise ValueError("entrypoint must contain a non-empty executable")
    return value


def _validate_timeout(value: float | int) -> float | int:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError("timeout_seconds must be a positive finite number")
    return value


class DockerRuntimeConfiguration(BoundaryModel):
    """Configuration for the hardened Docker Engine 1.45 runtime adapter."""

    socket_path: HostPath
    state_root: HostPath
    execution_domain_id: Annotated[Identifier, AfterValidator(_validate_label_id)]
    worker_id: Identifier
    incarnation_id: Identifier
    lease_epoch: Count
    image: Annotated[StrictStr, AfterValidator(_validate_image)]
    user: Annotated[StrictStr, AfterValidator(_validate_user)]
    entrypoint: Annotated[
        tuple[StrictStr, ...],
        Field(min_length=1),
        AfterValidator(_validate_entrypoint),
    ]
    pids_limit: Annotated[StrictInt, Field(ge=1, le=MAX_PIDS_LIMIT)]
    memory_bytes: Annotated[StrictInt, Field(ge=MIN_MEMORY_BYTES, le=MAX_MEMORY_BYTES)]
    cgroup_root: HostPath = str(DEFAULT_CGROUP_ROOT)
    timeout_seconds: Annotated[
        StrictFloat | StrictInt, AfterValidator(_validate_timeout)
    ] = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: Annotated[StrictInt, Field(gt=0)] = DEFAULT_MAX_RESPONSE_BYTES

    def capabilities(self) -> RuntimeCapabilities:
        """Return immutable capabilities advertised by the Docker runtime."""
        return RuntimeCapabilities(
            supports_resume=False,
            portable_handles=False,
            enforces_network_policy=True,
            isolates_tool_secrets=True,
            credential_proxy=False,
            protected_execution=True,
            plan_executors=frozenset({"worker_host"}),
            max_concurrent=None,
            default_stall_after=timedelta(minutes=15),
        )


CONFIG_SCHEMA: Final[JsonObject] = parse_json_object(
    DockerRuntimeConfiguration.model_json_schema()
)


def _utc_rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _labels_for_record(record: BindingRecord) -> dict[str, str]:
    return build_labels(
        domain=record.key.execution_domain_id,
        attempt=record.key.attempt_id,
        request_digest=record.key.request_digest,
        nonce=record.nonce,
        role=record.role,
    )


def _extract_state(data: Mapping[str, object]) -> dict[str, object]:
    raw_state = data.get("State")
    if not isinstance(raw_state, dict):
        raise VerificationError("invalid_state")
    return cast(dict[str, object], raw_state)


def _valid_started_at(state: Mapping[str, object]) -> str | None:
    raw = state.get("StartedAt")
    if not isinstance(raw, str) or not raw or raw == ZERO_TIMESTAMP:
        return None
    return raw


def _verify_volume(
    volume: Mapping[str, object] | None, name: str, labels: Mapping[str, str]
) -> None:
    if (
        volume is None
        or volume.get("Name") != name
        or volume.get("Driver") != "local"
        or volume.get("Labels") != labels
        or volume.get("Options") not in (None, {})
    ):
        raise VerificationError("volume_mismatch")


def _verify_unstarted(inspected: Mapping[str, object]) -> None:
    state = _extract_state(inspected)
    restart_count = inspected.get("RestartCount")
    pid = state.get("Pid")
    exit_code = state.get("ExitCode")
    if (
        state.get("Status") != "created"
        or state.get("Running", False) is not False
        or state.get("Restarting", False) is not False
        or state.get("Dead", False) is not False
        or state.get("Error", "") != ""
        or type(restart_count) is not int
        or restart_count != 0
        or type(pid) is not int
        or pid != 0
        or type(exit_code) is not int
        or exit_code != 0
        or state.get("StartedAt") != ZERO_TIMESTAMP
        or state.get("FinishedAt") != ZERO_TIMESTAMP
        or state.get("OOMKilled") is not False
    ):
        raise VerificationError("invalid_state")


def _bounded_exit_code(exit_code: int) -> int:
    if exit_code < MIN_EXIT_CODE or exit_code > MAX_EXIT_CODE:
        raise VerificationError("invalid_exit_code")
    return exit_code


def _handle_for_record(record: BindingRecord) -> Handle:
    data: JsonObject = {
        "container_id": record.container_id,
        "container_name": record.container_name,
        "volume_id": record.volume_id,
        "image_digest": record.image_digest,
        "labels_digest": record.labels_digest,
        "nonce": record.nonce,
        "role": record.role,
        "worker_id": record.key.worker_id,
        "incarnation_id": record.key.incarnation_id,
        "lease_epoch": record.key.lease_epoch,
        "dispatcher_id": record.key.dispatcher_id,
        "request_digest": record.key.request_digest,
    }
    return Handle(
        runtime=RUNTIME_NAME,
        attempt_id=record.key.attempt_id,
        execution_domain_id=record.key.execution_domain_id,
        host_hint=record.key.worker_id,
        data=JsonObjectField(data),
    )


def _container_evidence_for(
    record: BindingRecord, evidence: TerminationEvidence
) -> ContainerTerminationEvidence:
    return ContainerTerminationEvidence(
        container_id=evidence.container_id,
        labels=ContainerLabels(
            domain=record.key.execution_domain_id,
            attempt=record.key.attempt_id,
            request_digest=record.key.request_digest,
            nonce=record.nonce,
        ),
        image_digest=evidence.image_digest,
        restart_count=evidence.restart_count,
        started_at=parse_rfc3339(evidence.started_at, code="invalid_started_at"),
        confirmed_started_at=parse_rfc3339(
            evidence.started_at, code="invalid_started_at"
        ),
        status="exited",
        pid=0,
        cgroup_absent=evidence.cgroup_absent,
        oom_killed=evidence.oom_killed,
    )


def _phase_for_status(
    state: Literal["queued", "starting", "running", "exited", "lost"],
) -> RuntimePhase:
    if state == "queued":
        return "preparation"
    if state == "starting":
        return "preparation"
    if state == "running":
        return "execution"
    if state == "exited":
        return "sealing"
    return "failed"


def _require_str_field(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise VerificationError("invalid_handle")
    return value


def _require_int_field(data: Mapping[str, object], key: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise VerificationError("invalid_handle")
    return value


class DockerRuntime:
    """Hardened Docker Engine 1.45 adapter implementing the Runtime protocol."""

    name: str = RUNTIME_NAME
    config_schema: JsonObject = CONFIG_SCHEMA

    def __init__(
        self,
        config: DockerRuntimeConfiguration,
        *,
        engine: DockerEngine | None = None,
        registry: BindingRegistry | None = None,
    ) -> None:
        self.config = config
        self.execution_domain_id: str = config.execution_domain_id
        _, self._image_digest = validate_image_ref(config.image)
        self._cgroup_root = Path(config.cgroup_root)
        self.engine: DockerEngine = (
            engine
            if engine is not None
            else EngineClient.from_path(
                Path(config.socket_path),
                timeout_seconds=float(config.timeout_seconds),
                max_response_bytes=config.max_response_bytes,
            )
        )
        self.registry: BindingRegistry = (
            registry
            if registry is not None
            else BindingRegistry(Path(config.state_root))
        )

    def capabilities(self) -> RuntimeCapabilities:
        """Return immutable capabilities advertised by this Docker runtime."""
        return self.config.capabilities()

    def _emit_lifecycle(
        self, ctx: ProtocolContext, operation: str, outcome: str
    ) -> None:
        ctx.logger.emit(CONTAINER_LIFECYCLE, operation=operation, outcome=outcome)

    def _refuse(
        self,
        ctx: ProtocolContext,
        operation: str,
        code: str,
        message: str,
        *,
        retryable: bool = False,
    ) -> Never:
        ctx.logger.emit(OPERATION_REFUSED, operation=operation, code=code)
        raise KoraProtocolError(
            code, message, retryable, {"operation": operation}
        ) from None

    def _refuse_from_error(
        self,
        ctx: ProtocolContext,
        operation: str,
        error: EngineError | RegistryError | VerificationError | SpecValidationError,
    ) -> Never:
        if isinstance(error, SpecValidationError):
            self._refuse(
                ctx,
                operation,
                "invalid_spec",
                "the container specification is invalid",
            )
        code = error.code
        retryable = isinstance(error, EngineError) and code in _TRANSIENT_ENGINE_ERRORS
        self._refuse(
            ctx,
            operation,
            code,
            "the Docker runtime refused the operation",
            retryable=retryable,
        )

    def _validate_attempt_id(
        self, attempt_id: str, ctx: ProtocolContext, op: str
    ) -> None:
        if _CONTAINER_LABEL_VALUE.fullmatch(attempt_id) is None:
            self._refuse(
                ctx,
                op,
                "attempt_invalid",
                "the attempt identifier is invalid for Docker execution",
            )

    def _validate_grace(self, grace: timedelta, ctx: ProtocolContext, op: str) -> int:
        if grace < timedelta(0):
            self._refuse(
                ctx, op, "invalid_grace", "grace duration must be non-negative"
            )
        return max(0, math.ceil(grace.total_seconds()))

    def _binding_for_handle(
        self, handle: Handle, ctx: ProtocolContext, operation: str
    ) -> BindingRecord:
        if (
            handle.runtime != RUNTIME_NAME
            or handle.execution_domain_id != self.execution_domain_id
        ):
            self._refuse(
                ctx,
                operation,
                "handle_mismatch",
                "the handle does not belong to this Docker runtime",
            )
        data: Mapping[str, object] = handle.data
        try:
            key = BindingKey(
                attempt_id=handle.attempt_id,
                execution_domain_id=handle.execution_domain_id,
                worker_id=_require_str_field(data, "worker_id"),
                incarnation_id=_require_str_field(data, "incarnation_id"),
                lease_epoch=_require_int_field(data, "lease_epoch"),
                dispatcher_id=_require_str_field(data, "dispatcher_id"),
                request_digest=_require_str_field(data, "request_digest"),
            )
            record = self.registry.get(key)
        except (RegistryError, SpecValidationError, VerificationError) as error:
            self._refuse_from_error(ctx, operation, error)
        if record is None:
            self._refuse(
                ctx,
                operation,
                "binding_not_found",
                "no persisted binding matches this handle",
            )
        try:
            container_id = validate_container_id(data.get("container_id"))
        except EngineError as error:
            self._refuse_from_error(ctx, operation, error)
        if (
            record.container_id != container_id
            or record.container_name != data.get("container_name")
            or record.volume_id != data.get("volume_id")
            or record.image_digest != data.get("image_digest")
            or record.labels_digest != data.get("labels_digest")
            or record.nonce != data.get("nonce")
            or record.role != data.get("role")
        ):
            self._refuse(
                ctx,
                operation,
                "handle_mismatch",
                "the handle identity does not match the persisted binding",
            )
        return record

    def _find_single_binding(
        self, attempt_id: str, ctx: ProtocolContext, operation: str
    ) -> BindingRecord | None:
        self._validate_attempt_id(attempt_id, ctx, operation)
        try:
            matches = self.registry.find_by_attempt(
                attempt_id=attempt_id,
                execution_domain_id=self.execution_domain_id,
            )
        except (RegistryError, SpecValidationError) as error:
            self._refuse_from_error(ctx, operation, error)
        if len(matches) > 1:
            self._refuse(
                ctx,
                operation,
                "ambiguous_binding",
                "multiple persisted bindings match this attempt",
            )
        return matches[0] if matches else None

    def _verify_expected_labels(
        self, record: BindingRecord, ctx: ProtocolContext, operation: str
    ) -> dict[str, str]:
        try:
            labels = _labels_for_record(record)
        except SpecValidationError as error:
            self._refuse_from_error(ctx, operation, error)
        if compute_labels_digest(labels) != record.labels_digest:
            self._refuse(
                ctx,
                operation,
                "labels_digest_mismatch",
                "the persisted labels digest does not match binding identity",
            )
        return labels

    def _resolve_creating_record(
        self,
        record: BindingRecord,
        labels: Mapping[str, str],
        ctx: ProtocolContext,
        operation: str,
    ) -> BindingRecord | None:
        try:
            resolved_id = resolve_ambiguous_create(self.engine, record, labels)
            if resolved_id is None:
                return None
            return self.registry.record_created(record.key, container_id=resolved_id)
        except (EngineError, RegistryError, VerificationError) as error:
            self._refuse_from_error(ctx, operation, error)

    def _build_spec(
        self,
        key: BindingKey,
        nonce: str,
        env_map: Mapping[str, str],
        ctx: ProtocolContext,
    ) -> CandidateSpec:
        env = tuple(f"{name}={value}" for name, value in sorted(env_map.items()))
        try:
            return CandidateSpec(
                image=self.config.image,
                container_name=key.container_name(),
                volume_name=key.volume_name(),
                domain=key.execution_domain_id,
                attempt=key.attempt_id,
                request_digest=key.request_digest,
                nonce=nonce,
                entrypoint=self.config.entrypoint,
                user=self.config.user,
                pids_limit=self.config.pids_limit,
                memory_bytes=self.config.memory_bytes,
                role="candidate",
                env=env,
            )
        except SpecValidationError as error:
            self._refuse_from_error(ctx, "submit", error)

    def _verify_preloaded_image(self, ctx: ProtocolContext) -> None:
        try:
            image = self.engine.inspect_image(self.config.image)
        except EngineError as error:
            self._refuse_from_error(ctx, "submit", error)
        if image is None:
            self._refuse(
                ctx,
                "submit",
                "image_unavailable",
                "the pinned worker image is not preloaded locally",
            )
        raw_id = image.get("Id")
        if not isinstance(raw_id, str) or raw_id != self._image_digest:
            self._refuse(
                ctx,
                "submit",
                "image_digest_mismatch",
                "the preloaded image digest does not match configuration",
            )

    def _create_verified_container(
        self,
        record: BindingRecord,
        spec: CandidateSpec,
        ctx: ProtocolContext,
    ) -> BindingRecord:
        try:
            volume = self.engine.inspect_volume(spec.volume_name)
            if volume is None:
                volume = self.engine.create_volume(spec.volume_name, spec.labels)
            _verify_volume(volume, spec.volume_name, spec.labels)
        except (EngineError, VerificationError) as error:
            self._refuse_from_error(ctx, "submit", error)
        try:
            created = self.engine.create_container(
                spec.container_name, spec.to_engine_payload()
            )
        except EngineError as error:
            if error.code in _TRANSIENT_ENGINE_ERRORS:
                self._refuse(
                    ctx,
                    "submit",
                    "create_ambiguous",
                    "container creation outcome is ambiguous and requires recovery",
                    retryable=True,
                )
            self._refuse_from_error(ctx, "submit", error)
        try:
            container_id = validate_container_id(created.get("Id"))
            inspected = self.engine.inspect_container(container_id)
            if inspected is None:
                raise VerificationError("container_missing")
            verify_container_identity(
                inspected,
                expected_id=container_id,
                expected_name=record.container_name,
                expected_image_digest=record.image_digest,
                expected_labels=spec.labels,
                expected_labels_digest=record.labels_digest,
            )
            verify_hardened_config(inspected, expected_volume_id=record.volume_id)
            return self.registry.record_created(
                record.key, container_id=container_id, volume_id=record.volume_id
            )
        except (EngineError, RegistryError, VerificationError) as error:
            self._refuse_from_error(ctx, "submit", error)

    def _inspect_container(
        self, container_id: str, *, retry_transient: bool
    ) -> Mapping[str, object] | None:
        try:
            return self.engine.inspect_container(container_id)
        except EngineError as error:
            if not retry_transient or error.code not in _TRANSIENT_ENGINE_ERRORS:
                raise
        return self.engine.inspect_container(container_id)

    def _ensure_terminated(
        self,
        record: BindingRecord,
        *,
        stop_if_running: bool,
        timeout_seconds: int,
        ctx: ProtocolContext,
        operation: str,
        retry_inspection: bool = False,
    ) -> tuple[BindingRecord, TerminationEvidence]:
        labels = self._verify_expected_labels(record, ctx, operation)
        if (
            record.state in {BindingState.TERMINATED, BindingState.CLEANED}
            and record.termination is not None
        ):
            return record, record.termination
        if record.state == BindingState.CREATING:
            resolved = self._resolve_creating_record(record, labels, ctx, operation)
            if resolved is None:
                self._refuse(
                    ctx,
                    operation,
                    "termination_unconfirmed",
                    "container creation is ambiguous and termination is unconfirmed",
                    retryable=True,
                )
            record = resolved
        container_id = record.container_id
        if container_id is None:
            self._refuse(
                ctx,
                operation,
                "missing_container_id",
                "the persisted binding is missing a container identifier",
            )
        try:
            inspected = self._inspect_container(
                container_id, retry_transient=retry_inspection
            )
            if inspected is None:
                raise VerificationError("container_missing")
            verify_container_identity(
                inspected,
                expected_id=container_id,
                expected_name=record.container_name,
                expected_image_digest=record.image_digest,
                expected_labels=labels,
                expected_labels_digest=record.labels_digest,
            )
            restart_count = inspected.get("RestartCount")
            if isinstance(restart_count, bool) or restart_count != 0:
                raise VerificationError("container_restarted")
            state = _extract_state(inspected)
            started_at = _valid_started_at(state)
            if record.started_at is not None and started_at != record.started_at:
                raise VerificationError("started_at_changed")
            if record.started_at is None and started_at is not None:
                parse_rfc3339(started_at, code="invalid_started_at")
                record = self.registry.record_running(
                    record.key,
                    container_id=container_id,
                    started_at=started_at,
                )
            if stop_if_running and state.get("Status") == "running":
                self.engine.stop_container(
                    container_id, timeout_seconds=timeout_seconds
                )
                inspected = self.engine.inspect_container(container_id)
                if inspected is None:
                    raise VerificationError("container_missing")
            evidence = verify_termination(
                inspected,
                record,
                labels,
                cgroup_root=self._cgroup_root,
                verified_at=_utc_rfc3339(ctx.clock.now()),
            )
            terminated = self.registry.record_terminated(record.key, evidence)
            return terminated, evidence
        except (EngineError, RegistryError, VerificationError) as error:
            self._refuse_from_error(ctx, operation, error)

    async def workspace_target(
        self, attempt_id: str, ctx: ProtocolContext
    ) -> WorkspaceTarget:
        """Return the isolated container workspace path without exposing host paths."""
        self._validate_attempt_id(attempt_id, ctx, "workspace_target")
        return WorkspaceTarget(root="/work", host_path=None)

    async def submit(self, workload: Workload, ctx: ProtocolContext) -> Handle:
        """Reserve a durable binding and create or recover a hardened container."""
        self._validate_attempt_id(workload.attempt_id, ctx, "submit")
        if workload.execution_domain_id != self.execution_domain_id:
            self._refuse(
                ctx,
                "submit",
                "domain_mismatch",
                "the workload execution domain does not match this runtime",
            )
        if workload.secret_refs or workload.harness_credentials:
            self._refuse(
                ctx,
                "submit",
                "unsupported",
                "credential injection is not supported by this Docker runtime",
            )
        try:
            validate_digest(workload.execution_request_digest, "request_digest")
            key = BindingKey(
                attempt_id=workload.attempt_id,
                execution_domain_id=workload.execution_domain_id,
                worker_id=self.config.worker_id,
                incarnation_id=self.config.incarnation_id,
                lease_epoch=self.config.lease_epoch,
                dispatcher_id=workload.dispatcher_id,
                request_digest=workload.execution_request_digest,
            )
        except SpecValidationError as error:
            self._refuse_from_error(ctx, "submit", error)
        existing_for_attempt = self._find_single_binding(
            workload.attempt_id, ctx, "submit"
        )
        if existing_for_attempt is not None and existing_for_attempt.key != key:
            self._refuse(
                ctx,
                "submit",
                "binding_mismatch",
                "a different persisted binding already owns this attempt",
            )
        try:
            existing = self.registry.get(key)
        except RegistryError as error:
            self._refuse_from_error(ctx, "submit", error)
        if existing is not None:
            if existing.image_digest != self._image_digest:
                self._refuse(
                    ctx,
                    "submit",
                    "image_digest_mismatch",
                    "the persisted binding references a different image digest",
                )
            labels = self._verify_expected_labels(existing, ctx, "submit")
            if existing.state == BindingState.CREATING:
                resolved = self._resolve_creating_record(
                    existing, labels, ctx, "submit"
                )
                if resolved is not None:
                    self._emit_lifecycle(ctx, "submit", "recovered")
                    return _handle_for_record(resolved)
                self._verify_preloaded_image(ctx)
                spec = self._build_spec(key, existing.nonce, workload.env, ctx)
                created = self._create_verified_container(existing, spec, ctx)
                self._emit_lifecycle(ctx, "submit", "created")
                return _handle_for_record(created)
            self._emit_lifecycle(ctx, "submit", "existing")
            return _handle_for_record(existing)
        self._verify_preloaded_image(ctx)
        nonce = secrets.token_hex(16)
        spec = self._build_spec(key, nonce, workload.env, ctx)
        try:
            reserved = self.registry.reserve(
                key,
                image_digest=spec.image_digest,
                volume_id=spec.volume_name,
                labels_digest=spec.labels_digest,
                nonce=spec.nonce,
                role=spec.role,
                enforce_unique_attempt=True,
            )
        except RegistryError as error:
            self._refuse_from_error(ctx, "submit", error)
        created = self._create_verified_container(reserved, spec, ctx)
        self._emit_lifecycle(ctx, "submit", "created")
        return _handle_for_record(created)

    async def start(self, handle: Handle, ctx: ProtocolContext) -> None:
        """Verify hardening and start a previously created candidate container."""
        await self.start_if(handle, ctx, allowed=lambda: True)

    async def start_if(
        self, handle: Handle, ctx: ProtocolContext, *, allowed: Callable[[], bool]
    ) -> bool:
        """Recheck permission after inspection, immediately before Engine start."""
        record = self._binding_for_handle(handle, ctx, "start")
        labels = self._verify_expected_labels(record, ctx, "start")
        if record.container_id is None:
            self._refuse(
                ctx,
                "start",
                "missing_container_id",
                "the persisted binding is missing a container identifier",
            )
        if record.state == BindingState.RUNNING:
            try:
                inspected = self.engine.inspect_container(record.container_id)
                if inspected is None:
                    raise VerificationError("container_missing")
                verify_container_identity(
                    inspected,
                    expected_id=record.container_id,
                    expected_name=record.container_name,
                    expected_image_digest=record.image_digest,
                    expected_labels=labels,
                    expected_labels_digest=record.labels_digest,
                )
                state = _extract_state(inspected)
                if _valid_started_at(state) != record.started_at:
                    raise VerificationError("started_at_changed")
            except (EngineError, VerificationError) as error:
                self._refuse_from_error(ctx, "start", error)
            self._emit_lifecycle(ctx, "start", "already_running")
            return True
        if record.state != BindingState.CREATED:
            self._refuse(
                ctx,
                "start",
                "invalid_state",
                "the container cannot be started from its current state",
            )
        try:
            inspected = self.engine.inspect_container(record.container_id)
            if inspected is None:
                raise VerificationError("container_missing")
            verify_container_identity(
                inspected,
                expected_id=record.container_id,
                expected_name=record.container_name,
                expected_image_digest=record.image_digest,
                expected_labels=labels,
                expected_labels_digest=record.labels_digest,
            )
            verify_hardened_config(inspected, expected_volume_id=record.volume_id)
            _verify_unstarted(inspected)
            if not allowed():
                return False
            self.engine.start_container(record.container_id)
            after = self.engine.inspect_container(record.container_id)
            if after is None:
                raise VerificationError("container_missing")
            verify_container_identity(
                after,
                expected_id=record.container_id,
                expected_name=record.container_name,
                expected_image_digest=record.image_digest,
                expected_labels=labels,
                expected_labels_digest=record.labels_digest,
            )
            after_restart = after.get("RestartCount")
            if isinstance(after_restart, bool) or after_restart != 0:
                raise VerificationError("container_restarted")
            started_at = _valid_started_at(_extract_state(after))
            if started_at is None:
                raise VerificationError("missing_started_at")
            parse_rfc3339(started_at, code="invalid_started_at")
            self.registry.record_running(
                record.key,
                container_id=record.container_id,
                started_at=started_at,
            )
        except (EngineError, RegistryError, VerificationError) as error:
            self._refuse_from_error(ctx, "start", error)
        self._emit_lifecycle(ctx, "start", "started")
        return True

    def discard_unstarted(self, handle: Handle, ctx: ProtocolContext) -> None:
        """Discard a never-launched reservation without retiring its authority."""
        record = self._binding_for_handle(handle, ctx, "discard_unstarted")
        labels = self._verify_expected_labels(record, ctx, "discard_unstarted")
        container_id = record.container_id
        volume = record.volume_id
        try:
            if (
                record.state != BindingState.CREATED
                or record.started_at is not None
                or record.role != "candidate"
                or container_id is None
                or volume != record.key.volume_name()
            ):
                raise VerificationError("invalid_state")
            _verify_volume(self.engine.inspect_volume(volume), volume, labels)
            inspected = self.engine.inspect_container(container_id)
            if inspected is None:
                raise VerificationError("container_missing")
            verify_container_identity(
                inspected,
                expected_id=container_id,
                expected_name=record.container_name,
                expected_image_digest=record.image_digest,
                expected_labels=labels,
                expected_labels_digest=record.labels_digest,
            )
            verify_hardened_config(inspected, expected_volume_id=volume)
            _verify_unstarted(inspected)
            if not cgroup_v2_absent(container_id, self._cgroup_root):
                raise VerificationError("cgroup_still_present")
            self.engine.remove_unstarted_container(container_id)
            if self.engine.inspect_container(container_id) is not None:
                raise VerificationError("resource_still_present")
            _verify_volume(self.engine.inspect_volume(volume), volume, labels)
            self.engine.remove_volume(volume, force=False)
            if self.engine.inspect_volume(volume) is not None:
                raise VerificationError("resource_still_present")
        except (EngineError, VerificationError) as error:
            self._refuse_from_error(ctx, "discard_unstarted", error)
        self._emit_lifecycle(ctx, "discard_unstarted", "discarded")

    async def lookup(self, attempt_id: str, ctx: ProtocolContext) -> Handle | None:
        """Recover an existing binding handle for an attempt without creating one."""
        record = self._find_single_binding(attempt_id, ctx, "lookup")
        if record is None:
            return None
        labels = self._verify_expected_labels(record, ctx, "lookup")
        if record.state == BindingState.CREATING:
            resolved = self._resolve_creating_record(record, labels, ctx, "lookup")
            if resolved is None:
                return None
            record = resolved
        return _handle_for_record(record)

    async def adopt(self, handle: Handle, ctx: ProtocolContext) -> AdoptedSession:
        """Re-attach observationally to an existing container binding."""
        record = self._binding_for_handle(handle, ctx, "adopt")
        if record.state == BindingState.CLEANED:
            return AdoptedSession(
                handle=handle,
                phase="complete",
                prepared=None,
                journal_next=0,
                observational=True,
            )
        if record.state == BindingState.TERMINATED:
            return AdoptedSession(
                handle=handle,
                phase="sealing",
                prepared=None,
                journal_next=0,
                observational=True,
            )
        current = await self.status(handle, ctx)
        return AdoptedSession(
            handle=handle,
            phase=current.phase,
            prepared=None,
            journal_next=0,
            observational=True,
        )

    async def status(self, handle: Handle, ctx: ProtocolContext) -> RuntimeStatus:
        """Inspect current container status while enforcing identity invariants."""
        record = self._binding_for_handle(handle, ctx, "status")
        return self._status(record, ctx)

    def _status(
        self,
        record: BindingRecord,
        ctx: ProtocolContext,
        *,
        retry_inspection: bool = False,
    ) -> RuntimeStatus:
        now = ctx.clock.now()
        try:
            if record.state == BindingState.CLEANED and record.termination is not None:
                return RuntimeStatus(
                    state="exited",
                    exit_code=_bounded_exit_code(record.termination.exit_code),
                    phase="complete",
                    observed_at=now,
                )
            if (
                record.state == BindingState.TERMINATED
                and record.termination is not None
            ):
                return RuntimeStatus(
                    state="exited",
                    exit_code=_bounded_exit_code(record.termination.exit_code),
                    phase="sealing",
                    observed_at=now,
                )
            if record.state == BindingState.CREATING or record.container_id is None:
                return RuntimeStatus(
                    state="queued",
                    exit_code=None,
                    phase="preparation",
                    observed_at=now,
                )
            labels = self._verify_expected_labels(record, ctx, "status")
            inspected = self._inspect_container(
                record.container_id, retry_transient=retry_inspection
            )
            if inspected is None:
                return RuntimeStatus(
                    state="lost",
                    exit_code=None,
                    phase="failed",
                    observed_at=now,
                )
            verify_container_identity(
                inspected,
                expected_id=record.container_id,
                expected_name=record.container_name,
                expected_image_digest=record.image_digest,
                expected_labels=labels,
                expected_labels_digest=record.labels_digest,
            )
            restart_count = inspected.get("RestartCount")
            if isinstance(restart_count, bool) or restart_count != 0:
                raise VerificationError("container_restarted")
            state_map = _extract_state(inspected)
            if record.started_at is not None and (
                _valid_started_at(state_map) != record.started_at
            ):
                raise VerificationError("started_at_changed")
            raw_status = state_map.get("Status")
            mapped: Literal["queued", "starting", "running", "exited", "lost"]
            exit_code: int | None = None
            if raw_status == "created":
                mapped = "queued"
            elif raw_status == "running":
                mapped = "running"
            elif raw_status == "exited":
                raw_exit = state_map.get("ExitCode")
                if not isinstance(raw_exit, int) or isinstance(raw_exit, bool):
                    raise VerificationError("invalid_exit_code")
                exit_code = _bounded_exit_code(raw_exit)
                mapped = "exited"
            else:
                mapped = "lost"
            return RuntimeStatus(
                state=mapped,
                exit_code=exit_code,
                phase=_phase_for_status(mapped),
                observed_at=now,
            )
        except (EngineError, VerificationError) as error:
            self._refuse_from_error(ctx, "status", error)

    async def request_stop(
        self, handle: Handle, ctx: ProtocolContext, *, escalate_at_ns: int
    ) -> None:
        """Reinspect the original binding before retrying an ambiguous stop once."""
        record = self._binding_for_handle(handle, ctx, "request_stop")
        container_id = record.container_id
        if container_id is None:
            self._refuse(
                ctx, "request_stop", "missing_container_id", "missing container"
            )
        for attempt in range(2):
            status = self._status(record, ctx, retry_inspection=True)
            if status.state != "running":
                return
            if self._binding_for_handle(handle, ctx, "request_stop") != record:
                self._refuse(
                    ctx,
                    "request_stop",
                    "binding_mismatch",
                    "the original binding changed",
                )
            remaining = remaining_ns(escalate_at_ns, ctx.clock.monotonic_ns())
            timeout = (remaining + NANOSECONDS_PER_SECOND - 1) // NANOSECONDS_PER_SECOND
            try:
                self.engine.stop_container(container_id, timeout_seconds=timeout)
                return
            except EngineError as error:
                if (
                    error.code not in _TRANSIENT_ENGINE_ERRORS
                    or record.started_at is None
                ):
                    self._refuse_from_error(ctx, "request_stop", error)
                if (
                    attempt == 1
                    and self._status(record, ctx, retry_inspection=True).state
                    != "exited"
                ):
                    self._refuse_from_error(ctx, "request_stop", error)

    def confirm_cancellation(self, handle: Handle, ctx: ProtocolContext) -> None:
        """Persist termination after the worker has stopped the witnessed candidate."""
        record = self._binding_for_handle(handle, ctx, "cancel")
        self._ensure_terminated(
            record,
            stop_if_running=False,
            timeout_seconds=0,
            ctx=ctx,
            operation="cancel",
            retry_inspection=True,
        )
        self._emit_lifecycle(ctx, "cancel", "terminated")

    async def cancel(
        self, handle: Handle, grace: timedelta, ctx: ProtocolContext
    ) -> None:
        """Stop the container and durably persist verified termination evidence."""
        timeout_seconds = self._validate_grace(grace, ctx, "cancel")
        record = self._binding_for_handle(handle, ctx, "cancel")
        self._ensure_terminated(
            record,
            stop_if_running=True,
            timeout_seconds=timeout_seconds,
            ctx=ctx,
            operation="cancel",
        )
        self._emit_lifecycle(ctx, "cancel", "terminated")

    async def quiescence(
        self, handle: Handle, ctx: ProtocolContext
    ) -> NormalCompletionQuiescence:
        """Return container+cgroup_v2 completion evidence after durable verification."""
        record = self._binding_for_handle(handle, ctx, "quiescence")
        terminated, evidence = self._ensure_terminated(
            record,
            stop_if_running=False,
            timeout_seconds=0,
            ctx=ctx,
            operation="quiescence",
        )
        try:
            container_evidence = _container_evidence_for(terminated, evidence)
            observed_at = parse_rfc3339(
                evidence.verified_at, code="invalid_verified_at"
            )
        except VerificationError as error:
            self._refuse_from_error(ctx, "quiescence", error)
        self._emit_lifecycle(ctx, "quiescence", "verified")
        return NormalCompletionQuiescence(
            kind="normal_completion",
            attempt_id=terminated.key.attempt_id,
            execution_domain_id=terminated.key.execution_domain_id,
            record_ref=f"docker-term-{evidence.container_id[:24]}",
            observed_at=observed_at,
            scope=EvidenceScope.CONTAINER_CGROUP_V2,
            container=container_evidence,
        )

    async def retire(
        self, attempt_id: str, grace: timedelta, ctx: ProtocolContext
    ) -> TerminationReceipt:
        """Stop, persist container+cgroup_v2 evidence, then delete resources."""
        timeout_seconds = self._validate_grace(grace, ctx, "retire")
        record = self._find_single_binding(attempt_id, ctx, "retire")
        if record is None:
            self._refuse(
                ctx,
                "retire",
                "binding_not_found",
                "no persisted binding exists for this attempt",
            )
        terminated, evidence = self._ensure_terminated(
            record,
            stop_if_running=True,
            timeout_seconds=timeout_seconds,
            ctx=ctx,
            operation="retire",
        )
        try:
            container_evidence = _container_evidence_for(terminated, evidence)
            stopped_at = parse_rfc3339(evidence.finished_at, code="invalid_finished_at")
        except VerificationError as error:
            self._refuse_from_error(ctx, "retire", error)
        try:
            cleanup_verified_container(self.engine, self.registry, terminated.key)
        except (EngineError, RegistryError, VerificationError) as error:
            self._refuse_from_error(ctx, "retire", error)
        self._emit_lifecycle(ctx, "retire", "cleaned")
        return TerminationReceipt(
            kind="termination",
            attempt_id=terminated.key.attempt_id,
            execution_domain_id=terminated.key.execution_domain_id,
            retirement_id=f"docker-retire-{evidence.container_id[:24]}",
            stopped_at=stopped_at,
            evidence_ref=f"docker-term-{evidence.container_id[:24]}",
            scope=EvidenceScope.CONTAINER_CGROUP_V2,
            container=container_evidence,
        )

    async def release(self, handle: Handle, ctx: ProtocolContext) -> None:
        """Delete container and workspace volume only after termination is persisted."""
        record = self._binding_for_handle(handle, ctx, "release")
        try:
            cleanup_verified_container(self.engine, self.registry, record.key)
        except (EngineError, RegistryError, VerificationError) as error:
            self._refuse_from_error(ctx, "release", error)
        self._emit_lifecycle(ctx, "release", "cleaned")

    async def transfer_in(
        self,
        handle: Handle,
        item: TransferItem,
        chunks: AsyncIterator[bytes],
        ctx: ProtocolContext,
    ) -> None:
        self._refuse(ctx, "transfer_in", "unsupported", "transfer_in is unsupported")

    async def _unsupported_stream(
        self, ctx: ProtocolContext, operation: str
    ) -> AsyncIterator[Never]:
        self._refuse(ctx, operation, "unsupported", f"{operation} is unsupported")
        yield

    def events(
        self, handle: Handle, from_offset: int, ctx: ProtocolContext
    ) -> AsyncIterator[RawEvent]:
        return self._unsupported_stream(ctx, "events")

    async def heartbeat(self, handle: Handle, ctx: ProtocolContext) -> Liveness:
        self._refuse(ctx, "heartbeat", "unsupported", "heartbeat is unsupported")

    def transfer_out(
        self, handle: Handle, name: str, ctx: ProtocolContext
    ) -> AsyncIterator[bytes]:
        return self._unsupported_stream(ctx, "transfer_out")

    def read_log(
        self,
        handle: Handle,
        which: Literal["stdout", "stderr"],
        from_offset: int,
        ctx: ProtocolContext,
    ) -> AsyncIterator[bytes]:
        return self._unsupported_stream(ctx, "read_log")

    def read_transcript(
        self, handle: Handle, ctx: ProtocolContext
    ) -> AsyncIterator[bytes]:
        return self._unsupported_stream(ctx, "read_transcript")

    async def command_observation(
        self, handle: Handle, ctx: ProtocolContext
    ) -> CommandObservation:
        self._refuse(
            ctx,
            "command_observation",
            "unsupported",
            "command_observation is unsupported",
        )

    async def finalize(
        self,
        handle: Handle,
        authorization: PublicationAuthorization,
        ctx: ProtocolContext,
    ) -> VcsRef:
        self._refuse(ctx, "finalize", "unsupported", "finalize is unsupported")

    async def grant_history_status(
        self,
        attempt_id: str,
        current_grant: GrantBinding,
        snapshot: GrantHistorySnapshot,
        ctx: ProtocolContext,
    ) -> GrantHistoryProgress:
        self._refuse(
            ctx,
            "grant_history_status",
            "unsupported",
            "grant_history_status is unsupported",
        )

    async def accept_grant_history(
        self,
        attempt_id: str,
        current_grant: GrantBinding,
        page: GrantHistoryPage,
        ctx: ProtocolContext,
    ) -> GrantHistoryProgress:
        self._refuse(
            ctx,
            "accept_grant_history",
            "unsupported",
            "accept_grant_history is unsupported",
        )

    async def recovery(
        self,
        attempt_id: str,
        current_grant: GrantBinding,
        request: RecoveryRead,
        ctx: ProtocolContext,
    ) -> RecoveryProgress | RecoveryPage:
        self._refuse(ctx, "recovery", "unsupported", "recovery is unsupported")

    async def session_observation(
        self, handle: Handle, ctx: ProtocolContext
    ) -> SessionObservation:
        self._refuse(
            ctx,
            "session_observation",
            "unsupported",
            "session_observation is unsupported",
        )

    async def record_dispatcher_quiescence(
        self,
        attempt_id: str,
        acknowledgement: DispatcherQuiescence,
        grant: GrantBinding,
        ctx: ProtocolContext,
    ) -> None:
        self._refuse(
            ctx,
            "record_dispatcher_quiescence",
            "unsupported",
            "record_dispatcher_quiescence is unsupported",
        )
