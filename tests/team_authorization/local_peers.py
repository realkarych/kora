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
        "assert b'late' in sys.stdin.buffer.read()\n"
        "assert '--skill' in sys.argv and sys.argv[-1].endswith('screen.png')\n"
        "assert open('data').read() == 'original\\n'\n"
        "open('data','w').write('tested\\n')\n"
        f"sys.stdout.buffer.write({data!r})\n"
    )


def _codex(answer: str, ready: Path | None) -> str:
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
    config = configuration(Path("@scratch"))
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
    executable = (
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "assert 'KORA_WORKER_TOKEN' not in os.environ\n"
        "assert 'KORA_DATABASE_URL' not in os.environ\n"
        + (
            _pi()
            if harness == "pi"
            else (
                f"marker = {str(root / 'first')!r}\n"
                "if not os.path.exists(marker):\n"
                "    open(marker,'x').close()\n"
                "    sys.exit(1)\n"
                if scenario == "branch"
                else ""
            )
            + _codex(
                '{"ids":["M1"]}' if scenario == "report" else _ANSWER,
                root / "ready" if scenario == "cancel" else None,
            )
        )
    ).encode()
    files = {harness: executable}
    if harness == "codex":
        files["codex-code-mode-host"] = b"unused"
    for name, contents in tuple(files.items()):
        files[name + ".sha256"] = sha256(contents).hexdigest().encode()
    files["api-key"] = b"offline-private-fixture-key"
    for name, contents in files.items():
        file = directory / name
        file.write_bytes(contents)
        file.chmod(0o600)
    return directory
