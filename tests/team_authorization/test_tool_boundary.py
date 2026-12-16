import json
from pathlib import Path

import pytest

from kora.conformance.common import context_for
from kora.ir import ToolPolicy
from kora.ir.json import JsonObject
from kora.plugins.harness.codex.policy_input import policy_request
from kora.plugins.harness.codex.pre_tool_use import (
    HookInputRefused,
    decode_pre_tool_use,
)
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.protocols.harness import Enforcement
from kora.protocols.policy import PolicyLayers
from kora.protocols.worker_claim_policy import prepare_claim_policy, prepare_node_policy
from kora.runner.agent import BoundPolicy
from kora.runner.calls import ToolCallLedger, decide_call
from tests.plugins.harness.codex.test_pre_tool_use import LIMIT, encode, native_payload
from tests.plugins.policy.policy_support import debug_capture, update_patch, workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["Bash", "apply_patch"])
@pytest.mark.parametrize("earlier_deny", [True, False])
@pytest.mark.parametrize("protected", [True, False])
async def test_codex_permission_never_widens_and_the_runner_denies(
    tmp_path: Path, tool: str, earlier_deny: bool, protected: bool
) -> None:
    (tmp_path / "ordinary.txt").write_text("old\n", encoding="utf-8")
    command = "git status" if tool == "Bash" else update_patch("ordinary.txt")
    raw = encode(native_payload(tool=tool, command=command))
    namespace: JsonObject = {"allow": ["*"], "deny": [tool] if earlier_deny else []}
    node: JsonObject = {"allow": [tool], "deny": ["*"]}
    envelope = prepare_claim_policy(
        {"tool_policy": namespace}, 7, prepare_node_policy(node)
    )
    projected = json.loads(envelope.payload)["execution_policy"]
    values = projected["values"]
    layers = PolicyLayers(
        ToolPolicy.model_validate(values["namespace"]["tool_policy"]),
        ToolPolicy.model_validate(values["node"]["tool_policy"]),
    )
    paths = ("ordinary.txt",) if protected else ()

    call = decode_pre_tool_use(raw, max_bytes=LIMIT)
    request = policy_request(
        call, workspace=workspace(tmp_path), node_path="graph.agent"
    )
    with debug_capture() as capture:
        verdict = await decide_call(
            ToolCallLedger(),
            Enforcement("continue", None),
            BoundPolicy(AllowDenyPolicy(), context_for(capture)),
            request,
            layers,
            paths,
            False,
        )

    assert projected["namespace_revision"] == 7
    assert values["namespace"]["tool_policy"] == namespace
    assert values["node"]["tool_policy"] == node
    assert not verdict.allow
    assert verdict.cause is None
    assert verdict.decision is not None
    assert not verdict.decision.allow
    assert verdict.decision.reason in {
        "namespace.deny.0",
        "node.deny.0",
        "protected_path",
    }


@pytest.mark.parametrize("tool", ["mcp__local__inspect", "StructuredOutput", "Unknown"])
def test_codex_unrecognized_hook_cannot_enter_the_tool_free_profile(tool: str) -> None:
    raw = encode(native_payload(tool=tool))

    with pytest.raises(HookInputRefused):
        decode_pre_tool_use(raw, max_bytes=LIMIT)
