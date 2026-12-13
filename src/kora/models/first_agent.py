import re
from typing import Annotated, Final

from pydantic import Field, StrictInt, StringConstraints

from kora.ir.json import (
    JsonObject,
    JsonShapeError,
    parse_json_object,
)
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


def _check_profile(claim: WorkerClaim, installation: FirstAgentInstallation) -> None:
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


def _expected_request(
    claim: WorkerClaim, installation: FirstAgentInstallation, rendered_prompt: str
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
