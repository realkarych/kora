import pytest

from kora.ir.graph_json import ObjectReader
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import (
    FirstAgentInstallation,
    prepare_docker_team_request,
    prepare_team_request,
)
from kora.models.graphs import OpaqueObject
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.claude.personal_stream import CLAUDE_VERSION
from kora.protocols.evidence import EvidenceScope
from kora.protocols.first_agent import FirstAgentMismatch
from tests.engine.graph_output_cases import child
from tests.engine.test_container_evidence import make_team_worker


def claude_claim(runtime: str = "local") -> tuple[WorkerClaim, FirstAgentInstallation]:
    worker, claim, _ = make_team_worker(runtime, EvidenceScope.LEADER_GROUP_ENV_SWEEP)
    provider = worker.installation.harness.model_copy(
        update={"implementation_version": CLAUDE_VERSION}
    )
    config = OpaqueObject({**claim.resolved_config, "harness": "claude"})
    context = claim.execution_context.model_copy(update={"runtime": runtime})
    return (
        claim.model_copy(
            update={"resolved_config": config, "execution_context": context}
        ),
        worker.installation.model_copy(update={"harness": provider}),
    )


@pytest.mark.parametrize("runtime", ["local", "docker"])
def test_team_claude_request_preserves_policy_and_literal_input(runtime: str) -> None:
    claim, installation = claude_claim(runtime)
    prepare = (
        prepare_docker_team_request if runtime == "docker" else prepare_team_request
    )

    request = prepare(claim, installation, harness="claude", version=CLAUDE_VERSION)
    payload = ObjectReader(request.payload.decode()).object()

    assert child(payload, "providers", "harness") == installation.harness.record(
        "claude"
    )
    assert child(payload, "providers", "runtime") == installation.runtime.record(
        runtime
    )
    assert child(payload, "config", "tool_policy") == {"deny": ["*"]}
    assert payload["execution_policy"] == claim.execution_policy
    assert (
        request.prompt
        == "Classify\n\nInput data (JSON)\n" + canonical_bytes(claim.params).decode()
    )
    assert child(payload, "rendered")["prompt"] == request.prompt
    assert request.schema == claim.resolved_config["output_schema"]
    assert request.repository is None


@pytest.mark.parametrize(
    "change",
    ["policy", "repository", "harness", "version", "model", "effort", "temperature"],
)
@pytest.mark.parametrize("runtime", ["local", "docker"])
def test_team_claude_rejects_mismatched_claim(change: str, runtime: str) -> None:
    claim, installation = claude_claim(runtime)
    prepare = (
        prepare_docker_team_request if runtime == "docker" else prepare_team_request
    )
    config = OpaqueObject(claim.resolved_config)
    if change == "policy":
        config["tool_policy"] = {}
    elif change == "repository":
        config["workspace"] = {"repo": "site", "rev": "a" * 40}
    elif change == "harness":
        config["harness"] = "pi"
    elif change == "model":
        config["model"] = "custom"
    elif change == "effort":
        config["effort"] = "low"
    elif change == "temperature":
        config["temperature"] = 0.5
    claim = claim.model_copy(update={"resolved_config": config})
    version = "2.1.301" if change == "version" else CLAUDE_VERSION

    with pytest.raises(FirstAgentMismatch):
        prepare(claim, installation, harness="claude", version=version)
