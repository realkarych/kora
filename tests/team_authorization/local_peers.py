import json
import os
import sys
from hashlib import sha256
from pathlib import Path

from kora.plugins.harness.codex.launch_configuration import (
    CODEX_VERSION,
    MODEL_PROVIDER,
    PROVIDER_KEY,
)
from tests.plugins.harness.claude.personal_peer import STREAM
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import STARTED, TURN, frame
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_chatgpt import configuration, thread
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID
from tests.plugins.harness.pi.test_coding_stream import coding_wire

_ANSWER = '{"text":"analyzed"}'


def _claude(root: Path, scenario: str) -> str:
    mode = {"branch": "connected", "cancel": "block"}
    answer = _ANSWER if scenario == "branch" else '{"ids":["M1"]}'
    if scenario == "feedback":
        answer = '{"M1":"delivery","M2":"billing","M3":"delivery","M4":"billing"}'
    return (
        f"""
import json,signal
from pathlib import Path
assert os.environ["ANTHROPIC_API_KEY"] == "offline-private-fixture-key"
assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
assert "ANTHROPIC_BASE_URL" not in os.environ
assert "CLAUDE_CONFIG_DIR" not in os.environ
assert Path(os.environ["HOME"]).parent == Path(os.environ["TMPDIR"])
assert "--strict-mcp-config" in sys.argv
assert "--no-session-persistence" in sys.argv
assert sys.argv[sys.argv.index("--model")+1] == "claude-sonnet-5-5"
schema = json.loads(sys.argv[sys.argv.index("--json-schema")+1])
assert "$schema" not in schema
request = json.loads(sys.stdin.buffer.read())
content = request["message"]["content"]
assert "late" in content[0]["text"]
key_source = {"none" if scenario == "subscription" else "ANTHROPIC_API_KEY"!r}
mode = {mode.get(scenario, "complete")!r}
answer = {answer!r}
assert json.loads(answer).keys() == schema["properties"].keys()
if {scenario!r} == "feedback":
    assert len(content) == 1 and content[0]["type"] == "text"
    instruction, data = content[0]["text"].split("\\n\\nInput data (JSON)\\n")
    assert instruction.startswith("Classify each customer message")
    assert json.loads(data) == dict(M1="late", M2="refund", M3="lost", M4="charge")
    with open({str(root / "received")!r}, "x"):
        pass
if {scenario!r} == "malformed":
    marker = Path({str(root / "first")!r})
    if not marker.exists():
        marker.touch(exist_ok=False)
        answer = '{{"ids":42}}'

if mode == "connected":
    assert "Run tests." in content[1]["text"]
    assert content[2]["source"]["media_type"] == "image/png"
    config = Path(sys.argv[sys.argv.index("--mcp-config")+1])
    assert config.parent == Path(os.environ["HOME"]) / ".claude"
    assert "offline" in json.loads(config.read_text())["mcpServers"]
    assert Path("data").read_text() == "original\\n"
    Path("data").write_text("tested\\n")
else:
    assert not os.listdir() and "--mcp-config" not in sys.argv
    if mode == "block":
        Path({str(root / "ready")!r}).write_text(str(os.getpid()))
"""
        + STREAM
    )


def _pi() -> str:
    data = (
        coding_wire(image=True, answer=_ANSWER)
        .replace(b"openai-codex-responses", b"openai-responses")
        .replace(b"openai-codex", b"kora-team")
        .replace(b"gpt-6-sol", b"gpt-5.4")
    )
    return (
        "assert os.environ['KORA_PI_API_KEY'] == 'offline-private-fixture-key'\n"
        "assert 'kora-team/gpt-5.4' in sys.argv\n"
        "os.set_blocking(1, False)\n"
        "assert os.get_blocking(0)\n"
        "os.set_blocking(1, True)\n"
        "assert b'late' in sys.stdin.buffer.read()\n"
        "assert '--skill' in sys.argv and sys.argv[-1].endswith('screen.png')\n"
        "assert open('data').read() == 'original\\n'\n"
        "open('data','w').write('tested\\n')\n"
        f"sys.stdout.buffer.write({data!r})\n"
    )


def _codex(answer: str, ready: Path | None) -> str:
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
    config = configuration(Path("@scratch"), team=True)
    config["model_provider"] = MODEL_PROVIDER
    config["model"] = "gpt-5.4"
    config["model_providers"] = {
        MODEL_PROVIDER: {
            "base_url": "https://api.openai.com/v1",
            "env_key": PROVIDER_KEY,
            "wire_api": "responses",
            "requires_openai_auth": False,
            "supports_websockets": False,
        }
    }
    started = (
        json.dumps(thread(Path("@cwd")))
        .replace('"openai"', json.dumps(MODEL_PROVIDER))
        .replace('"fixture"', '"gpt-5.4"')
    )
    responses: dict[str, object] = {
        "initialize": {
            "userAgent": f"kora/{CODEX_VERSION} (test)",
            "platformFamily": "unix",
            "platformOs": "linux" if sys.platform == "linux" else "macos",
            "codexHome": "@home",
        },
        "account/read": {"requiresOpenaiAuth": False, "account": None},
        "config/read": {"config": config},
        "thread/start": json.loads(started),
        "mcpServerStatus/list": {"data": [], "nextCursor": None},
        "turn/start": STARTED,
    }
    frames = frame({"method": usage.method, "params": usage.params}) + terminal_frame(
        terminal_params([item(answer)], thread=THREAD_ID, turn=TURN)
    )
    return f"""
import json,signal
ready = {str(ready) if ready is not None else None!r}
assert os.environ["CODEX_API_KEY"] == "offline-private-fixture-key"
raw = {json.dumps(responses)!r}
raw = raw.replace("@cwd",os.getcwd()).replace("@home",os.environ["CODEX_HOME"])
raw = raw.replace("@scratch",os.environ["TMPDIR"])
raw = raw.replace("/usr/bin:/bin",{os.defpath!r})
answers = json.loads(raw)
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialized":
        continue
    if method == "turn/start":
        assert "late" in request["params"]["input"][0]["text"]
    print(json.dumps({{"id":request["id"],"result":answers[method]}}),flush=True)
    if method == "turn/start":
        if ready is not None:
            with open(ready,"x") as file:
                file.write(str(os.getpid()))
            signal.pause()
        sys.stdout.buffer.write({frames!r})
        sys.stdout.flush()
        break
"""


def provision_peer(root: Path, harness: str, scenario: str) -> Path:
    directory = root / "agent"
    directory.mkdir(mode=0o700)
    if harness == "claude":
        body = _claude(root, scenario)
    elif harness == "pi":
        body = _pi()
    else:
        body = _codex(
            '{"ids":["M1"]}' if scenario == "report" else _ANSWER,
            root / "ready" if scenario == "cancel" else None,
        )
        if scenario == "branch":
            body = (
                f"marker = {str(root / 'first')!r}\n"
                "if not os.path.exists(marker):\n"
                "    open(marker,'x').close()\n"
                "    sys.exit(1)\n"
            ) + body
    executable = (
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "assert 'KORA_WORKER_TOKEN' not in os.environ\n"
        "assert 'KORA_DATABASE_URL' not in os.environ\n" + body
    ).encode()
    files = {harness: executable}
    if harness == "codex":
        files["codex-code-mode-host"] = b"unused"
    for name, contents in tuple(files.items()):
        files[name + ".sha256"] = sha256(contents).hexdigest().encode()
    if harness == "claude" and scenario == "branch":
        files["mcp.json"] = b'{"mcpServers":{"offline":{"command":"offline"}}}'
    files["api-key"] = b"offline-private-fixture-key"
    for name, contents in files.items():
        file = directory / name
        file.write_bytes(contents)
        file.chmod(0o600)
    return directory
