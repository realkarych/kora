import json
import os
import sys
from pathlib import Path

from kora.ir.json import JsonObject
from kora.plugins.harness.claude.personal import claude_launch
from kora.plugins.harness.codex.personal import FRAME_BYTES
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.processes import GatedProcess, start_gated

PEER_START = """
import json, os, signal, sys

prompt, answer, mode, started, expected = sys.argv[1:]
key_source = "ANTHROPIC_API_KEY" if mode == "api" else "none"
request = json.loads(sys.stdin.buffer.read())
assert request["type"] == "user" and request["message"]["role"] == "user"
assert request["message"]["content"][0] == {"type": "text", "text": prompt}
assert "KORA_TOKEN" not in os.environ
types = [item["type"] for item in request["message"]["content"]]
assert types == json.loads(expected)
if not os.path.exists(".git"):
    assert not os.listdir()
if started:
    with open(os.path.join(started, str(os.getpid())), "x"):
        pass

"""

STREAM_INIT = """
def send(kind, **data):
    event = dict(type=kind, session_id="session", **data)
    if kind == "system":
        if mode in ("mcp", "connected", "project", "unannounced"):
            source = "project" if mode == "project" else "dynamic"
            event["mcp_servers"] = [
                {"name":"offline","source":source,"status":"connected"}
            ]
            if mode != "unannounced":
                event["tools"].append("mcp__offline__status")
        if mode in ("read_only", "extra_tool"):
            event["permissionMode"] = "dontAsk"
            event["tools"] = ["StructuredOutput"]
            if mode == "extra_tool":
                event["tools"].append("Bash")
        if mode == "version":
            event["claude_code_version"] = "2.1.301"
    if kind == "assistant" and mode in ("connected", "project", "unannounced"):
        event["message"]["content"][0]["name"] = "mcp__offline__status"
    if kind == "assistant" and mode == "read_only":
        event["message"]["content"][0]["name"] = "StructuredOutput"
        event["message"]["content"][0]["input"] = json.loads(answer)
    if kind == "result":
        if mode == "usage":
            event["modelUsage"][model]["inputTokens"] = 1
        if mode == "mismatch":
            event["structured_output"] = {"summary":"wrong"}
        if mode == "session":
            event["session_id"] = "another"
        if mode == "denied":
            event["permission_denials"] = [{"tool_name":"Read"}]
        if mode == "retries":
            event["subtype"] = "error_max_structured_output_retries"
            event["is_error"] = True
            event["structured_output"] = None
    print(json.dumps(event), flush=True)
    if kind == "result" and mode == "trailing":
        print("{}", flush=True)

model = "claude-sonnet-5-5"
send("system", subtype="init", cwd=os.getcwd(), claude_code_version="2.1.302",
    permissionMode="bypassPermissions", apiKeySource=key_source, model=model,
    plugins=[], mcp_servers=[],
    tools=["Bash","Read","Edit","Write","WebFetch","WebSearch",
        "StructuredOutput"])
"""

STREAM = (
    STREAM_INIT
    + """
usage = dict(input_tokens=50, cache_read_input_tokens=20,
    cache_creation_input_tokens=30, output_tokens=10)
send("assistant", timestamp="2026-12-23T01:23:45.001Z", message=dict(
    id="response", role="assistant", model=model, usage=usage,
    content=[dict(type="tool_use", id="call", name="Bash",
        input={"command":"private command"})]))
if mode == "block":
    signal.pause()
send("user", timestamp="2026-12-23T01:23:45.100Z", message=dict(role="user",
    content=[dict(type="tool_result", tool_use_id="call",
        content="private shell output")]))
try:
    value = json.loads(answer)
except ValueError:
    value = None
send("result", subtype="success", terminal_reason="completed", permission_denials=[],
    num_turns=2, is_error=False, result=answer, structured_output=value, usage=usage,
    modelUsage={model:dict(inputTokens=50,cacheReadInputTokens=20,
        cacheCreationInputTokens=30,
        outputTokens=10,thinkingTokens=2, costUSD=0.00125,costBasis="list",
        provider="firstParty")})
if mode == "fail":
    sys.exit(1)
"""
)


PEER = PEER_START + STREAM


def claude_peer(
    root: Path,
    workspace: AgentWorkspace,
    *,
    prompt: str,
    schema: JsonObject,
    answer: str,
    mode: str = "complete",
    started: Path | None = None,
) -> GatedProcess:
    launch = claude_launch(
        Path(sys.executable),
        root / ".claude",
        root,
        workspace,
        output_schema=schema,
        read_only=mode in ("read_only", "extra_tool"),
    )
    native_schema = {key: value for key, value in schema.items() if key != "$schema"}
    assert (
        json.loads(launch.argv[launch.argv.index("--json-schema") + 1]) == native_schema
    )
    expected = ["text"] * (1 + len(workspace.skills)) + ["image"] * len(
        workspace.images
    )
    argv = (
        sys.executable,
        "-I",
        "-c",
        PEER,
        prompt,
        answer,
        mode,
        str(started or ""),
        json.dumps(expected),
    )
    clock = SystemClock()
    descriptor = os.open(workspace.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return start_gated(
            launch.model_copy(update={"argv": argv}),
            new_operation_id(),
            descriptor,
            clock.monotonic_ns() + 10_000_000_000,
            clock,
            stdio_limit=FRAME_BYTES,
            separate_stdin=True,
        )
    finally:
        os.close(descriptor)
