from kora.plugins.runtime.docker.engine import (
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    ENGINE_API_VERSION,
    DockerEngine,
    EngineClient,
    EngineError,
    validate_container_id,
)
from kora.plugins.runtime.docker.registry import (
    BindingCorruptError,
    BindingKey,
    BindingMismatchError,
    BindingRecord,
    BindingRegistry,
    BindingState,
    CleanupRefusedError,
    RegistryError,
    TerminationEvidence,
)
from kora.plugins.runtime.docker.runtime import (
    CONFIG_SCHEMA,
    CONTAINER_LIFECYCLE,
    OPERATION_REFUSED,
    RUNTIME_NAME,
    DockerRuntime,
    DockerRuntimeConfiguration,
)
from kora.plugins.runtime.docker.spec import (
    LABEL_ATTEMPT,
    LABEL_DOMAIN,
    LABEL_NONCE,
    LABEL_REQUEST_DIGEST,
    LABEL_ROLE,
    CandidateSpec,
    SpecValidationError,
    build_labels,
    compute_labels_digest,
    validate_image_ref,
)
from kora.plugins.runtime.docker.verifier import (
    DEFAULT_CGROUP_ROOT,
    VerificationError,
    cgroup_paths,
    cgroup_v2_absent,
    cleanup_verified_container,
    resolve_ambiguous_create,
    verify_container_identity,
    verify_hardened_config,
    verify_termination,
)
from kora.protocols.metadata import ProtocolName, ProviderMetadata


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.RUNTIME, RUNTIME_NAME, DockerRuntime, CONFIG_SCHEMA, "1"
    )


__all__ = [
    "CONFIG_SCHEMA",
    "CONTAINER_LIFECYCLE",
    "DEFAULT_CGROUP_ROOT",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "ENGINE_API_VERSION",
    "LABEL_ATTEMPT",
    "LABEL_DOMAIN",
    "LABEL_NONCE",
    "LABEL_REQUEST_DIGEST",
    "LABEL_ROLE",
    "OPERATION_REFUSED",
    "RUNTIME_NAME",
    "BindingCorruptError",
    "BindingKey",
    "BindingMismatchError",
    "BindingRecord",
    "BindingRegistry",
    "BindingState",
    "CandidateSpec",
    "CleanupRefusedError",
    "DockerEngine",
    "DockerRuntime",
    "DockerRuntimeConfiguration",
    "EngineClient",
    "EngineError",
    "RegistryError",
    "SpecValidationError",
    "TerminationEvidence",
    "VerificationError",
    "build_labels",
    "cgroup_paths",
    "cgroup_v2_absent",
    "cleanup_verified_container",
    "compute_labels_digest",
    "provider_metadata",
    "resolve_ambiguous_create",
    "validate_container_id",
    "validate_image_ref",
    "verify_container_identity",
    "verify_hardened_config",
    "verify_termination",
]
