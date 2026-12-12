import re
from hashlib import sha256
from typing import Annotated, Final, cast

from pydantic import Field, StrictInt, StringConstraints, ValidationError

from kora.ir.config import NodeLimits
from kora.ir.cost import PriceRevision
from kora.ir.graph_json import ObjectReader
from kora.ir.json import (
    MAX_CANONICAL_BYTES,
    CanonicalBudget,
    JsonObject,
    JsonShapeError,
    parse_json_object,
    validate_owned_json,
)
from kora.ir.node import ToolPolicy
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.worker_claims import WorkerClaim
from kora.protocols.boundary import BoundaryModel
from kora.protocols.first_agent import FirstAgentInputs, FirstAgentMismatch
from kora.protocols.harness import (
    AgentExecution,
    AgentPolicyLayer,
    AgentPolicyLayers,
    HarnessValueRefused,
    SessionInputs,
    prompt_digest,
)
from kora.protocols.identity import Identifier

ULID: Final = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$"


class FirstAgentProvider(BoundaryModel):
    selection_id: Annotated[str, StringConstraints(strict=True, pattern=ULID)]
    selection_revision: Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]
    implementation_version: Annotated[
        str, StringConstraints(strict=True, pattern=r"^[ -~]{1,64}$")
    ]

    def record(self, name: str) -> JsonObject:
        return {
            "name": name,
            "implementation_version": self.implementation_version,
            "selection_id": self.selection_id,
            "selection_revision": self.selection_revision,
        }


class FirstAgentInstallation(BoundaryModel):
    execution_domain_id: Identifier
    runtime: FirstAgentProvider
    vcs: FirstAgentProvider
    harness: FirstAgentProvider


def _check_profile(claim: WorkerClaim, installation: FirstAgentInstallation) -> str:
    context = claim.execution_context
    template = claim.resolved_config.get("prompt")
    if (
        claim.mode != "execute"
        or claim.lease_epoch != 1
        or claim.grant_history.count != 1
        or claim.process is None
        or not claim.process.leads_group
        or claim.permitted_actions != ("seal_request",)
        or claim.execution_request is not None
        or claim.handle is not None
        or claim.acknowledged_segment_offset != 0
        or claim.node_path != "agent"
        or context.kind != "agent"
        or context.runtime != "local"
        or context.vcs != "git"
        or context.execution_semantics != "kora.execution.v1"
        or not all(
            re.fullmatch(ULID, value)
            for value in (claim.run_id, claim.attempt_id, context.graph_version_id)
        )
        or claim.execution_domain_id != installation.execution_domain_id
        or installation.harness.implementation_version != "fake-1"
        or claim.input_bindings
        or claim.resources
        or claim.secret_aliases
        or context.protected_paths
        or claim.price_table_id != claim.price_table.id
        or claim.resolved_config.keys() != {"harness", "prompt", "workspace"}
        or claim.resolved_config.get("harness") != "claude"
        or claim.resolved_config.get("workspace") != {"repo": "local"}
        or not isinstance(template, str)
    ):
        raise FirstAgentMismatch()
    return template


def _expected_request(
    claim: WorkerClaim, installation: FirstAgentInstallation, rendered_prompt: str
) -> JsonObject:
    context = claim.execution_context
    retry: JsonObject = {
        "interpretation": "kora.disabled-retry-policies.v1",
        "retry": {"max_attempts": 1},
        "provider_retry": {"max_wait": "0s"},
        "infrastructure_retry": {"max_attempts": 1},
    }
    expected_retry = canonical_bytes(retry)
    validate_owned_json(context.retry_policy, CanonicalBudget(len(expected_retry)))
    if canonical_bytes(context.retry_policy) != expected_retry:
        raise FirstAgentMismatch()
    return {
        "version": 1,
        "attempt_id": claim.attempt_id,
        "run_id": claim.run_id,
        "node_path": claim.node_path,
        "kind": context.kind,
        "graph": {
            "version_id": context.graph_version_id,
            "contract_digest": context.execution_contract_digest,
            "semantics": context.execution_semantics,
        },
        "deadline": parse_json_object(claim.deadline.model_dump(mode="json")),
        "input_bindings": [],
        "render_profile": "kora.jinja2.v1",
        "config": claim.resolved_config,
        "rendered": {
            "prompt": rendered_prompt,
            "system_prompt_append": None,
            "workspace_revision": None,
        },
        "limits": claim.limits,
        "protected_paths": [],
        "retry_policy": retry,
        "retry_source": None,
        "feedback": None,
        "providers": {
            "runtime": installation.runtime.record("local"),
            "vcs": installation.vcs.record("git"),
            "harness": installation.harness.record("fake"),
        },
        "publication": None,
        "resources": [],
        "secret_aliases": {},
        "price_table": parse_json_object(claim.price_table.model_dump(mode="json")),
        "execution_policy": claim.execution_policy,
    }


def _layer(value: JsonObject) -> AgentPolicyLayer:
    policy = ToolPolicy.model_validate(value.get("tool_policy", {}))
    if policy.extensions:
        raise FirstAgentMismatch()
    return AgentPolicyLayer(allow=policy.allow, deny=policy.deny)


def _execution(document: JsonObject) -> AgentExecution:
    policy = cast(JsonObject, document["execution_policy"])
    values = cast(JsonObject, policy["values"])
    namespace = cast(JsonObject, values["namespace"])
    node = cast(JsonObject, values["node"])
    if (
        policy["semantics"] != "kora.execution.v1"
        or namespace.get("require_protected_execution")
        or namespace.get("require_protected_resources")
        or namespace.get("require_network_enforcement")
    ):
        raise FirstAgentMismatch()
    return AgentExecution(
        harness=cast(str, cast(JsonObject, document["config"])["harness"]),
        node_path=cast(str, document["node_path"]),
        runtime_attempt=1,
        policy_layers=AgentPolicyLayers(namespace=_layer(namespace), node=_layer(node)),
        output_format=False,
    )


def check_first_agent_request(
    claim: WorkerClaim,
    installation: FirstAgentInstallation,
    rendered_prompt: str,
    request: bytes,
    *,
    size: int,
    digest: str,
) -> FirstAgentInputs:
    if (
        type(size) is not int
        or not 0 < len(request) == size <= MAX_CANONICAL_BYTES
        or "sha256:" + sha256(request).hexdigest() != digest
    ):
        raise FirstAgentMismatch()
    template = _check_profile(claim, installation)
    try:
        expected = _expected_request(claim, installation, rendered_prompt)
        validate_owned_json(expected, CanonicalBudget(size))
        if canonical_bytes(expected) != request:
            raise FirstAgentMismatch()
        document = ObjectReader(request.decode("utf-8")).object()
        limits = cast(JsonObject, document["limits"])
        stall = limits.pop("stall_after_us", None)
        if (
            not isinstance(stall, str)
            or not re.fullmatch(r"0|[1-9][0-9]{0,18}", stall)
            or limits.keys() - {"max_events"}
            or ("max_events" in limits and type(limits["max_events"]) is not int)
        ):
            raise FirstAgentMismatch()
        prompt = cast(str, cast(JsonObject, document["rendered"])["prompt"])
        price = PriceRevision.model_validate(document["price_table"])
        deadline = claim.deadline.value
        return FirstAgentInputs(
            request=request,
            request_digest=digest,
            run_id=claim.run_id,
            grant=claim.current_grant,
            history=claim.grant_history,
            deadline=None if deadline is None else deadline.deadline(),
            execution=_execution(document),
            session=SessionInputs(
                prompt=prompt,
                prompt_digest=prompt_digest(prompt),
                price_table_id=price.id,
                price_table=price,
                limits=NodeLimits.model_validate(limits),
            ),
            template=template,
            stall_after_us=stall,
        )
    except (JsonShapeError, HarnessValueRefused, ValidationError, UnicodeError):
        raise FirstAgentMismatch() from None
