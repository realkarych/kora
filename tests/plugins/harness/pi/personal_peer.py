import json
import os
import sys
from pathlib import Path

from kora.ir.agent_workspace import DEFAULT_OPTIONS, HarnessOptions
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.personal import FRAME_BYTES
from kora.plugins.harness.pi.personal import pi_launch
from kora.plugins.harness.video import VideoInput
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.processes import GatedProcess, start_gated

PEER = """
import base64, json, os, sys
from pathlib import Path
assert not os.listdir()
payload, answer, config_json, *tail = sys.argv[1:]
cfg = json.loads(config_json)
assert sys.stdin.buffer.read() == payload.encode()
mime = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
blocks = [{"type": "text", "text": payload}]
for raw in cfg["images"]:
    path = Path(raw)
    blocks.append({
        "type": "image",
        "mimeType": mime[path.suffix.lower()],
        "data": base64.b64encode(path.read_bytes()).decode("ascii"),
    })
user = {"role": "user", "content": blocks}
assistant = {
    "role": "assistant",
    "provider": "openai-codex",
    "api": "openai-codex-responses",
    "model": cfg["model"],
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
tools = [] if cfg["no_tools"] else [
    {"name": name, "description": "tool", "parameters": {}}
    for name in ("read", "write", "edit", "bash")
]
system = {"role": "system", "content": "", "toolsAdded": tools}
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
    options: HarnessOptions = DEFAULT_OPTIONS,
    images: tuple[Path, ...] = (),
    video: VideoInput | None = None,
    advertise_tools: bool | None = None,
    reported_model: str | None = None,
) -> GatedProcess:
    home, workspace = root / "home", root / "workspace"
    home.mkdir()
    (home / "auth.json").touch(mode=0o600)
    if images or video is not None:
        workspace.mkdir(mode=0o700)
        target = AgentWorkspace(
            workspace, images, (), "/usr/bin:/bin", False, video=video
        )
    else:
        target = AgentWorkspace.scratch(workspace, "/usr/bin:/bin")
    launch = pi_launch(Path(sys.executable), home, root, target, settings=options)
    no_tools = options.tools is False
    model = options.model if isinstance(options.model, str) else "gpt-6-sol"
    if no_tools:
        assert "--no-tools" in launch.argv
        assert "--no-context-files" in launch.argv
        assert launch.argv[launch.argv.index("--model") + 1] == f"openai-codex/{model}"
    else:
        assert "--no-tools" not in launch.argv
        assert "--no-context-files" not in launch.argv
    config = json.dumps(
        {
            "model": model if reported_model is None else reported_model,
            "no_tools": not advertise_tools
            if advertise_tools is not None
            else no_tools,
            "images": [str(path) for path in images],
        }
    )
    payload = f"Output JSON schema\n{canonical_bytes(schema).decode()}\n\n{prompt}"
    tail = () if frames is None else (frames.decode(),)
    argv = (sys.executable, "-I", "-c", PEER, payload, answer, config, *tail)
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
