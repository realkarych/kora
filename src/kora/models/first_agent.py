import re
from dataclasses import dataclass
from typing import Annotated, Final

from pydantic import Field, StrictInt, StringConstraints

from kora.ir.json import (
    JsonObject,
    JsonShapeError,
    parse_json_object,
)
from kora.ir.text import PLACEHOLDERS
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.worker_claims import WorkerClaim
from kora.protocols.boundary import BoundaryModel
from kora.protocols.first_agent import (
    FirstAgentInputs,
    FirstAgentMismatch,
    FirstAgentSource,
    project_first_agent_request,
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


def check_personal_grant(
    claim: WorkerClaim, installation: FirstAgentInstallation, kind: str
) -> None:
    _check_grant(claim, installation, kind, runtime="local")


def _check_grant(
    claim: WorkerClaim, installation: FirstAgentInstallation, kind: str, *, runtime: str
) -> None:
    context = claim.execution_context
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
        or context.kind != kind
        or context.runtime != runtime
        or context.vcs != "git"
        or context.execution_semantics != "kora.execution.v1"
        or not all(
            re.fullmatch(ULID, value)
            for value in (claim.run_id, claim.attempt_id, context.graph_version_id)
        )
        or claim.execution_domain_id != installation.execution_domain_id
        or claim.resources
        or claim.secret_aliases
        or context.protected_paths
        or claim.price_table_id != claim.price_table.id
        or claim.resolved_config.get("workspace") != {"repo": "local"}
        or (
            kind == "agent" and not isinstance(claim.resolved_config.get("prompt"), str)
        )
    ):
        raise FirstAgentMismatch()


def _check_profile(claim: WorkerClaim, installation: FirstAgentInstallation) -> None:
    check_personal_grant(claim, installation, "agent")
    if (
        claim.node_path != "agent"
        or installation.harness.implementation_version != "fake-1"
        or claim.input_bindings
        or claim.resolved_config.keys() != {"harness", "prompt", "workspace"}
        or claim.resolved_config.get("harness") != "claude"
    ):
        raise FirstAgentMismatch()


def _expected_request(
    claim: WorkerClaim,
    installation: FirstAgentInstallation,
    rendered_prompt: str,
    *,
    harness: str = "fake",
) -> JsonObject:
    context = claim.execution_context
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
        "retry_policy": context.retry_policy,
        "retry_source": None,
        "feedback": None,
        "providers": {
            "runtime": installation.runtime.record(context.runtime),
            "vcs": installation.vcs.record("git"),
            "harness": installation.harness.record(harness),
        },
        "publication": None,
        "resources": [],
        "secret_aliases": {},
        "price_table": parse_json_object(claim.price_table.model_dump(mode="json")),
        "execution_policy": claim.execution_policy,
    }


def check_first_agent_request(
    claim: WorkerClaim,
    installation: FirstAgentInstallation,
    rendered_prompt: str,
    request: bytes,
    *,
    size: int,
    digest: str,
) -> FirstAgentInputs:
    if type(size) is not int or len(request) != size:
        raise FirstAgentMismatch()
    _check_profile(claim, installation)
    try:
        expected = _expected_request(claim, installation, rendered_prompt)
        projected = project_first_agent_request(
            expected, FirstAgentSource(request, digest)
        )
    except JsonShapeError:
        raise FirstAgentMismatch() from None
    return FirstAgentInputs(
        request=request,
        request_digest=digest,
        run_id=projected.run_id,
        attempt_id=projected.attempt_id,
        grant=claim.current_grant,
        history=claim.grant_history,
        deadline=projected.deadline,
        execution=projected.execution,
        session=projected.session,
        template=projected.template,
        stall_after_us=projected.stall_after_us,
    )


@dataclass(frozen=True, slots=True, repr=False)
class PersonalRequest:
    payload: bytes
    prompt: str
    schema: JsonObject


def prepare_personal_request(
    claim: WorkerClaim, installation: FirstAgentInstallation, *, version: str
) -> PersonalRequest:
    return _literal_request(claim, installation, version=version, team=False)


def prepare_team_request(
    claim: WorkerClaim, installation: FirstAgentInstallation, *, version: str
) -> PersonalRequest:
    return _literal_request(claim, installation, version=version, team=True)


def prepare_docker_team_request(
    claim: WorkerClaim, installation: FirstAgentInstallation, *, version: str
) -> PersonalRequest:
    return _literal_request(
        claim, installation, version=version, team=True, runtime="docker"
    )


def _literal_request(
    claim: WorkerClaim,
    installation: FirstAgentInstallation,
    *,
    version: str,
    team: bool,
    runtime: str = "local",
) -> PersonalRequest:
    _check_grant(claim, installation, "agent", runtime=runtime)
    config = claim.resolved_config
    schema = config.get("output_schema")
    prompt = config.get("prompt")
    binding: JsonObject = {
        "source": "run_parameter",
        "run_id": claim.run_id,
        "path": [],
    }
    keys = {"harness", "prompt", "output_schema", "workspace"}
    policy: JsonObject = {}
    if team:
        keys.add("tool_policy")
        policy = {"deny": ["*"]}
        if (
            config.get("tool_policy") != policy
            or not isinstance(prompt, str)
            or not prompt.strip()
            or any(marker in prompt for marker in PLACEHOLDERS)
            or not isinstance(schema, dict)
            or schema.get("type") != "object"
            or len(canonical_bytes(claim.params)) > 65536
        ):
            raise FirstAgentMismatch()
    if (
        installation.harness.implementation_version != version
        or version == "fake-1"
        or config.keys() != keys
        or config["harness"] != "codex"
        or not isinstance(schema, dict)
        or not isinstance(prompt, str)
        or len(claim.input_bindings) != 1
        or next(iter(claim.input_bindings.values())) != binding
        or claim.execution_policy.get("values")
        != {"namespace": {}, "node": {"tool_policy": policy}}
        or claim.execution_policy.get("semantics")
        != claim.execution_context.execution_semantics
    ):
        raise FirstAgentMismatch()
    rendered = (
        prompt
        + "\n\nInput data (JSON)\n"
        + canonical_bytes(claim.params).decode("utf-8")
    )
    request = _expected_request(claim, installation, rendered, harness="codex")
    request["input_bindings"] = [{"name": next(iter(claim.input_bindings)), **binding}]
    request["render_profile"] = "kora.literal-json.v1"
    return PersonalRequest(canonical_bytes(request), rendered, schema)
