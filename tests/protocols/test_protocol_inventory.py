import inspect
from types import ModuleType

from kora.protocols import (
    attempt_trace,
    attempt_trace_masking,
    common,
    deadlines,
    evidence,
    harness,
    history,
    identity,
    policy,
    report,
    runtime,
    secret_patterns,
    secret_value,
    secrets,
    vcs,
)

INVENTORY: dict[ModuleType, tuple[str, ...]] = {
    attempt_trace: (
        "TRACE_VERSION",
        "DEFAULT_MAX_TRACE_BYTES",
        "MAX_TRACE_BYTES",
        "TraceVersion",
        "TraceRole",
        "TraceKind",
        "TraceView",
        "Availability",
        "ReadRange",
        "TraceRefused",
        "TraceTurn",
        "TraceCandidate",
        "TraceSummary",
        "TraceIndex",
        "AttemptTrace.summary",
        "AttemptTrace.digest",
        "TraceWriter.append",
        "TraceWriter.gap",
        "TraceWriter.finish",
        "decode_trace",
        "TracePage",
        "read_trace_page",
        "TraceCursorScope.encode",
        "TraceCursorScope.decode",
    ),
    attempt_trace_masking: (
        "TraceRefused",
        "TraceSecrets.for_field",
        "TraceSecrets.check_current",
        "TraceSecrets.hits",
        "MaskedText",
        "mask_chunks",
        "utf8_prefix",
    ),
    secret_patterns: ("KEY_PATTERNS", "PATTERN_SPAN", "SecretMatcher.hits"),
    secret_value: (
        "SecretValue.reveal",
        "SecretScope.admit",
        "SecretScope.admission",
        "SecretScope.release",
        "SecretAdmission.admit",
        "SecretTransfer",
    ),
    common: (
        "ProtocolContext",
        "SecretResolver.resolve",
        "ProviderProtocol.capabilities",
        "BoundaryModel",
        "Pending",
    ),
    deadlines: ("ExecutionDeadline", "ScopeKind", "DEADLINE_GRACE"),
    identity: (
        "ProcessIdentity.identity_key",
        "ProcessIdentitySource.current",
        "GrantBinding",
        "Handle",
        "Sha256",
        "Instant",
    ),
    evidence: (
        "EvidenceScope",
        "ContainerLabels",
        "ContainerTerminationEvidence",
        "DispatcherQuiescence",
        "TerminationReceipt",
        "NormalCompletionQuiescence",
        "DispatcherClosure",
        "PublicationOutcome",
        "ClosureEvidence",
    ),
    report: ("AttemptError", "TerminalReport"),
    history: (
        "GrantHistorySnapshot",
        "GrantHistoryPosition",
        "GrantHistoryPage",
        "GrantHistoryProgress",
        "ClosureSnapshot",
        "ClosurePosition",
        "EvidenceDisposition",
        "RecoveryRead",
        "RecoveryProgress",
        "RecoveryPage",
        "RecoveryEvidence",
        "chain_seed",
        "chain_step",
        "extend",
        "read_grant_history_page",
        "read_recovery_read",
    ),
    runtime: (
        "RuntimeCapabilities",
        "Workload",
        "TransferItem",
        "RuntimePhase",
        "RuntimeStatus",
        "AdoptedSession",
        "RawEvent",
        "Liveness",
        "ArtifactRef",
        "ResourceRef",
        "PublicationAuthorization",
        "CaptureFacts",
        "ResourceFact",
        "CommandObservation",
        "SessionResultObservation",
        "SessionFailedObservation",
        "SessionObservation",
        *(
            f"Runtime.{method}"
            for method in (
                "capabilities",
                "workspace_target",
                "submit",
                "transfer_in",
                "start",
                "lookup",
                "adopt",
                "status",
                "events",
                "heartbeat",
                "transfer_out",
                "read_log",
                "read_transcript",
                "command_observation",
                "finalize",
                "cancel",
                "grant_history_status",
                "accept_grant_history",
                "recovery",
                "quiescence",
                "session_observation",
                "record_dispatcher_quiescence",
                "retire",
                "release",
            )
        ),
    ),
    secrets: (
        "SecretsProvider.resolve",
        "SecretsProvider.list_names",
        "SecretsProvider.capabilities",
        "SecretsCapabilities",
    ),
    vcs: (
        "WorkspaceRef",
        "WorkspaceTarget",
        "VcsCapabilities",
        "CheckoutRequest",
        "PublishRequest",
        "PlanFile",
        "PlanStep",
        "CheckoutPlan",
        "PublishPlan",
        "PublicationInput",
        "InspectionContent",
        "InspectionManifest",
        "PreparedPublication",
        "CredentialMode",
        "Binding",
        "BindingRevision",
        "CredentialRequest",
        "CredentialRights",
        "IssuedCredential",
        "Vcs.capabilities",
        "Vcs.acquire_credential",
        "Vcs.checkout_plan",
        "Vcs.publish_plan",
        "Vcs.head_sha",
    ),
    policy: (
        "PolicyReason",
        "ToolCallRequest",
        "PolicyLayers",
        "PolicyDecision",
        "PolicyCapabilities",
        "Policy.capabilities",
        "Policy.validate",
        "Policy.decide",
        "PolicyClient.decide",
    ),
    harness: (
        "HarnessCapabilities",
        "SessionFile",
        "Placement",
        "SessionSpec",
        "SessionInputs",
        "prompt_digest",
        "AgentExecution",
        "LaunchInputs",
        "LaunchEnd",
        "Launch.kill",
        "Launch.ended",
        "LaunchContext.allocate",
        "NormalisedEvent",
        "EVENT_ADAPTER",
        "RunnerCause",
        "Enforcement",
        "EventSink.emit",
        "EventSink.observe_dropped",
        "EventSink.enforcement",
        "EventSink.termination",
        "RunnerOutcome",
        "OutputCandidate",
        "EventSummary",
        "SessionResult",
        "HarnessAdapter.capabilities",
        "HarnessAdapter.check_config",
        "HarnessAdapter.build_session_spec",
        "HarnessAdapter.run",
        "HarnessAdapter.finalise",
        "HarnessAdapter.installed_version",
    ),
}
ANNOTATED: dict[object, tuple[str, ...]] = {
    harness.HarnessAdapter: (
        "name",
        "config_schema",
        "egress_hosts",
        "tested_versions",
        "reserved_env",
    ),
    policy.Policy: ("name", "config_schema"),
    runtime.Runtime: ("name", "config_schema", "execution_domain_id"),
    vcs.Vcs: ("name", "config_schema"),
    harness.Launch: ("cli_path",),
    harness.LaunchContext: ("placements",),
}


def resolves(owner: object, dotted: str) -> bool:
    for part in dotted.split("."):
        if not hasattr(owner, part):
            return False
        owner = getattr(owner, part)
    return True


def test_protocol_inventory() -> None:
    missing = [
        f"{module}.{name}"
        for module, names in INVENTORY.items()
        for name in names
        if not resolves(module, name)
    ]

    assert missing == []


def test_protocol_attributes_are_declared() -> None:
    missing = [
        f"{owner}.{name}"
        for owner, names in ANNOTATED.items()
        for name in names
        if name not in getattr(owner, "__annotations__", {})
    ]

    assert missing == []


def test_runtime_methods_take_context_last() -> None:
    methods = [
        name
        for name, member in vars(runtime.Runtime).items()
        if inspect.isfunction(member) and not name.startswith("_")
    ]
    without_context = [
        name
        for name in methods
        if name != "capabilities"
        and list(inspect.signature(getattr(runtime.Runtime, name)).parameters.values())[
            -1
        ].annotation
        is not common.ProtocolContext
    ]

    assert len(methods) == 24
    assert without_context == []
