import os
import sys
from pathlib import Path

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.personal import FRAME_BYTES
from kora.plugins.harness.pi.personal import pi_launch
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.processes import GatedProcess, start_gated

PEER = """
import json, os, sys
assert not os.listdir()
payload, answer, *tail = sys.argv[1:]
assert sys.stdin.buffer.read() == payload.encode()
user = {"role": "user", "content": [{"type": "text", "text": payload}]}
assistant = {
    "role": "assistant",
    "provider": "openai-codex",
    "api": "openai-codex-responses",
    "model": "gpt-6-sol",
    "stopReason": "pending",
    "content": [],
}
final = {
    **assistant,
    "stopReason": "stop",
    "rawStopReason": "completed",
    "content": [{"type": "text", "text": answer}],
    "usage": {
        "input": 50, "cacheRead": 20, "cacheWrite": 30, "output": 10,
        "totalTokens": 110,
    },
}
def send(kind, **data):
    print(json.dumps({"type": kind, **data}))
send("session", version=3)
send("agent_start")
send("turn_start")
system = {"role": "system", "content": "", "toolsAdded": [
    {"name": name, "description": "tool", "parameters": {}}
    for name in ("read","write","edit","bash")
]}
send("message_start", message=system)
send("message_end", message=system)
send("message_start", message=user)
send("message_end", message=user)
send("message_start", message=assistant)
for event in (
    {"type":"text_start"}, {"type":"text_delta","delta":answer},
    {"type":"text_end","content":answer},
):
    send("message_update", assistantMessageEvent={"contentIndex":0,**event},
         usage=final["usage"])
if tail:
    sys.stdout.write(tail[0])
    sys.exit(0)
send("message_end", message=final)
send("turn_end", message=final, toolResults=[])
send("agent_end", messages=[system, user, final], willRetry=False)
send("agent_settled", aborted=False)
"""


def pi_peer(
    root: Path,
    *,
    prompt: str,
    schema: JsonObject,
    answer: str,
    frames: bytes | None = None,
) -> GatedProcess:
    home, workspace = root / "home", root / "workspace"
    home.mkdir()
    (home / "auth.json").touch(mode=0o600)
    launch = pi_launch(
        Path(sys.executable),
        home,
        root,
        AgentWorkspace.scratch(workspace, "/usr/bin:/bin"),
    )
    payload = f"Output JSON schema\n{canonical_bytes(schema).decode()}\n\n{prompt}"
    tail = () if frames is None else (frames.decode(),)
    argv = (sys.executable, "-I", "-c", PEER, payload, answer, *tail)
    clock = SystemClock()
    descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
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
