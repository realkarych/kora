import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StrictInt, StrictStr, StringConstraints, ValidationError

from kora.ir.config import NodeLimits
from kora.ir.cost import PriceRevision
from kora.ir.graph_json import GraphValueRejected, ObjectReader
from kora.ir.json import (
    MAX_CANONICAL_BYTES,
    CanonicalBudget,
    JsonObject,
    JsonObjectField,
    JsonShapeError,
    parse_json_object,
    validate_owned_json,
)
from kora.ir.node import ToolPolicy
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.boundary import BoundaryModel
from kora.protocols.deadline_records import DeadlineEnvelope
from kora.protocols.deadlines import ExecutionDeadline
from kora.protocols.harness import (
    AgentExecution,
    AgentPolicyLayer,
    AgentPolicyLayers,
    HarnessValueRefused,
    SessionInputs,
    SessionSpec,
    prompt_digest,
)
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import Count, GrantBinding
from kora.protocols.runtime import Workload
from kora.protocols.vcs import CheckoutPlan
from kora.protocols.worker_claim_policy import prepare_claim_policy, prepare_node_policy
from kora.protocols.worker_claim_wire import ClaimWireRejected


@dataclass(frozen=True, slots=True, repr=False)
class SummaryReference:
    name: str
    node_path: str
    attempt_id: str
    version_id: str
    summary_digest: str

    def descriptor(self) -> JsonObject:
        return {
            "node_path": self.node_path,
            "agent_attempt_id": self.attempt_id,
            "artifact_version_id": self.version_id,
            "summary_digest": self.summary_digest,
        }


class FirstAgentMismatch(ValueError):
    def __init__(self) -> None:
        super().__init__("the first agent inputs do not match")


@dataclass(frozen=True, slots=True, repr=False)
class FirstAgentSource:
    request: bytes
    request_digest: str

    def check_bytes(self) -> None:
        if (
            not 0 < len(self.request) <= MAX_CANONICAL_BYTES
            or "sha256:" + sha256(self.request).hexdigest() != self.request_digest
        ):
            raise FirstAgentMismatch()


@dataclass(frozen=True, slots=True, repr=False)
class FirstAgentProjection:
    request: bytes
    request_digest: str
    run_id: str
    attempt_id: str
    deadline: ExecutionDeadline | None
    execution: AgentExecution
    session: SessionInputs
    template: str
    stall_after_us: str

    @property
    def source(self) -> FirstAgentSource:
        return FirstAgentSource(self.request, self.request_digest)

    def config(self) -> JsonObject:
        return {
            "harness": self.execution.harness,
            "prompt": self.template,
            "workspace": {"repo": "local"},
        }

    def check_spec(self, spec: SessionSpec) -> None:
        if (
            spec.harness != "fake"
            or spec.adapter_version != "fake-1"
            or spec.prompt != self.session.prompt
            or spec.price_table_id != self.session.price_table_id
            or spec.options
            or spec.files
            or spec.resume_handle is not None
            or canonical_bytes(spec.price_table)
            != canonical_bytes(
                parse_json_object(self.session.price_table.model_dump(mode="json"))
            )
        ):
            raise FirstAgentMismatch()


@dataclass(frozen=True, slots=True, repr=False)
class FirstAgentInputs(FirstAgentProjection):
    grant: GrantBinding
    history: GrantHistorySnapshot

    def check_workload(self, workload: Workload) -> FirstAgentProjection:
        grant = self.grant
        process = workload.dispatcher_process
        if (
            workload.attempt_id != self.history.attempt_id
            or workload.execution_domain_id != grant.execution_domain_id
            or workload.dispatcher_id != grant.dispatcher_id
            or process is None
            or not process.leads_group
            or grant.process is None
            or process.model_dump() != grant.process.model_dump()
        ):
            raise FirstAgentMismatch()
        return project_first_agent_workload(workload, self.source)


_Ulid = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
]


class _Graph(BoundaryModel):
    version_id: _Ulid
    contract_digest: Annotated[
        str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")
    ]
    semantics: Literal["kora.execution.v1"]


class _Provider(BoundaryModel):
    name: StrictStr
    implementation_version: Annotated[
        str, StringConstraints(strict=True, pattern=r"^[ -~]{1,64}$")
    ]
    selection_id: _Ulid
    selection_revision: Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]


class _Providers(BoundaryModel):
    runtime: _Provider
    vcs: _Provider
    harness: _Provider


class _Rendered(BoundaryModel):
    prompt: StrictStr
    system_prompt_append: None
    workspace_revision: None


class _PolicyValues(BoundaryModel):
    namespace: JsonObjectField
    node: JsonObjectField


class _Policy(BoundaryModel):
    values: _PolicyValues
    namespace_revision: Count
    semantics: Literal["kora.execution.v1"]


class _Document(BoundaryModel):
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    attempt_id: _Ulid
    run_id: _Ulid
    node_path: Literal["agent"]
    kind: Literal["agent"]
    graph: _Graph
    deadline: DeadlineEnvelope
    input_bindings: tuple[()]
    render_profile: Literal["kora.jinja2.v1"]
    config: JsonObjectField
    rendered: _Rendered
    limits: JsonObjectField
    protected_paths: tuple[()]
    retry_policy: JsonObjectField
    retry_source: None
    feedback: None
    providers: _Providers
    publication: None
    resources: tuple[()]
    secret_aliases: JsonObjectField
    price_table: PriceRevision
    execution_policy: _Policy


def _layer(value: JsonObject) -> AgentPolicyLayer:
    policy = ToolPolicy.model_validate(value.get("tool_policy", {}))
    if policy.extensions:
        raise FirstAgentMismatch()
    return AgentPolicyLayer(allow=policy.allow, deny=policy.deny)


def _execution(policy: _Policy) -> AgentExecution:
    namespace = policy.values.namespace
    node = policy.values.node
    if (
        namespace.get("require_protected_execution")
        or namespace.get("require_protected_resources")
        or namespace.get("require_network_enforcement")
    ):
        raise FirstAgentMismatch()
    prepared = prepare_claim_policy(
        namespace,
        policy.namespace_revision,
        prepare_node_policy(node.get("tool_policy")),
    )
    checked = ObjectReader(prepared.payload.decode()).object()
    if canonical_bytes(checked) != canonical_bytes(
        {"execution_policy": policy.model_dump(mode="json")}
    ):
        raise FirstAgentMismatch()
    return AgentExecution(
        harness="claude",
        node_path="agent",
        runtime_attempt=1,
        policy_layers=AgentPolicyLayers(namespace=_layer(namespace), node=_layer(node)),
        output_format=False,
    )


def _disabled_retry_policy() -> JsonObject:
    return {
        "interpretation": "kora.disabled-retry-policies.v1",
        "retry": {"max_attempts": 1},
        "provider_retry": {"max_wait": "0s"},
        "infrastructure_retry": {"max_attempts": 1},
    }


def project_first_agent_request(
    document: JsonObject, source: FirstAgentSource
) -> FirstAgentProjection:
    source.check_bytes()
    try:
        validate_owned_json(document, CanonicalBudget(len(source.request)))
        if canonical_bytes(document) != source.request:
            raise FirstAgentMismatch()
        value = _Document.model_validate(ObjectReader(source.request.decode()).object())
        template = value.config.get("prompt")
        providers = value.providers
        limits = dict(value.limits)
        stall = limits.pop("stall_after_us", None)
        if (
            not isinstance(template, str)
            or not isinstance(stall, str)
            or not re.fullmatch(r"0|[1-9][0-9]{0,18}", stall)
            or limits.keys() - {"max_events"}
            or ("max_events" in limits and type(limits["max_events"]) is not int)
            or value.secret_aliases
            or providers.runtime.name != "local"
            or providers.vcs.name != "git"
            or providers.harness.name != "fake"
            or providers.harness.implementation_version != "fake-1"
            or canonical_bytes(value.retry_policy)
            != canonical_bytes(_disabled_retry_policy())
        ):
            raise FirstAgentMismatch()
        prompt = value.rendered.prompt
        deadline = value.deadline.value
        result = FirstAgentProjection(
            request=source.request,
            request_digest=source.request_digest,
            run_id=value.run_id,
            attempt_id=value.attempt_id,
            deadline=None if deadline is None else deadline.deadline(),
            execution=_execution(value.execution_policy),
            session=SessionInputs(
                prompt=prompt,
                prompt_digest=prompt_digest(prompt),
                price_table_id=value.price_table.id,
                price_table=value.price_table,
                limits=NodeLimits.model_validate(limits),
            ),
            template=template,
            stall_after_us=stall,
        )
        if result.config() != value.config:
            raise FirstAgentMismatch()
        return result
    except (
        JsonShapeError,
        GraphValueRejected,
        HarnessValueRefused,
        ValidationError,
        ClaimWireRejected,
        UnicodeError,
    ):
        raise FirstAgentMismatch() from None


def _require_local_checkout(workload: Workload) -> None:
    checkout = workload.checkout_request
    if (
        checkout is None
        or checkout.repo != "local"
        or checkout.branch != "kora-attempt"
        or checkout.protected_paths
        or checkout.pinned is not None
        or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", checkout.rev)
        or not isinstance(workload.checkout, CheckoutPlan)
        or workload.checkout.credentials
    ):
        raise FirstAgentMismatch()


def project_first_agent_workload(
    workload: Workload, source: FirstAgentSource
) -> FirstAgentProjection:
    _require_local_checkout(workload)
    if (
        workload.plan_executor != "runner"
        or workload.publish is not None
        or workload.env
        or workload.secret_refs
        or workload.harness_credentials
        or workload.artifact_inputs
        or workload.resources
        or workload.kind != "agent"
        or workload.execution_request_digest != source.request_digest
        or workload.session_spec is None
    ):
        raise FirstAgentMismatch()
    result = project_first_agent_request(workload.execution_request, source)
    if (
        workload.attempt_id != result.attempt_id
        or workload.deadline != result.deadline
        or workload.resolved_config != result.config()
        or canonical_bytes(workload.limits)
        != canonical_bytes(
            {
                "stall_after_us": result.stall_after_us,
                **result.session.limits.model_dump(mode="json"),
            }
        )
    ):
        raise FirstAgentMismatch()
    result.check_spec(workload.session_spec)
    return result
