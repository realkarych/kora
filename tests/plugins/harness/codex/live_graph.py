import json
import os
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from kora.graph import Harness
from kora.ir.cost import UsageRow
from kora.ir.json import JsonObject, parse_json_object
from kora.models.graphs import DeployResponse
from kora.models.run_events import RunEventPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.plugins.harness.claude.personal_stream import MODEL as CLAUDE_MODEL

GRAPH = Path(__file__).resolve().parents[4] / "examples" / "feedback" / "graph.py"
CLI = Path(sys.prefix) / "bin" / "kora"
MESSAGES = (
    (
        "Delivery was a week late",
        "I was billed twice",
        "The courier lost my parcel",
        "My invoice total is wrong",
    ),
    (
        "Reverse this duplicate charge",
        "My order never arrived",
        "The tax was charged twice",
        "Shipped to the wrong house",
    ),
)


def environment() -> dict[str, str]:
    return {
        key: os.environ[key]
        for key in ("PATH", "HOME", "TMPDIR", "LANG", "USER")
        if key in os.environ
    }


def cli(directory: Path, env: dict[str, str], *arguments: str) -> JsonObject:
    result = subprocess.run(
        (str(CLI), *arguments),
        cwd=directory,
        env=env,
        timeout=30,
        check=True,
        stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
    )
    return parse_json_object(json.loads(result.stdout), max_depth=64)


@dataclass(frozen=True, slots=True)
class LiveSettings:
    executable: Path
    directory: Path
    harness: Harness

    def service_environment(self) -> dict[str, str]:
        key = f"KORA_PERSONAL_{self.harness.name}"
        return {**environment(), key: str(self.executable)}

    def source(self, example: Path) -> str:
        source = example.read_text()
        if "Harness.CODEX" not in source:
            raise RuntimeError("missing example harness")
        return source.replace("Harness.CODEX", f"Harness.{self.harness.name}")


def parse_settings(args: list[str]) -> LiveSettings:
    flags = {"--pi": Harness.PI, "--claude": Harness.CLAUDE}
    harness = Harness.CODEX
    if args and args[0] in flags:
        harness = flags[args[0]]
        args = args[1:]
    if len(args) != 2 or any(arg.startswith("-") for arg in args):
        raise SystemExit("Expected [--pi | --claude] EXECUTABLE NEW_STATE_DIRECTORY.")
    return LiveSettings(Path(args[0]).absolute(), Path(args[1]).resolve(), harness)


def valid_usage(row: UsageRow, harness: Harness) -> bool:
    if row.billing_class != "subscription" or row.source:
        return False
    if harness is Harness.CLAUDE:
        return (
            row.model == CLAUDE_MODEL
            and (row.reported_usd is None or row.basis == "harness_list")
            and "output_tokens" in row.known_token_fields
            and row.output_tokens > 0
        )
    return row.reported_usd is None


@contextmanager
def serving(
    settings: LiveSettings,
    *,
    restart: bool,
    coding: str | None = None,
) -> Generator[dict[str, str], None, None]:
    directory = settings.directory
    service = settings.service_environment()
    if coding is not None:
        service["KORA_REPOSITORIES"] = coding
    credentials = directory / "credentials"
    path = directory / ("restart.log" if restart else "startup.log")
    with (
        path.open("xb") as logs,
        (directory / "restart" if restart else credentials).open("xb") as output,
    ):
        process = subprocess.Popen(
            (str(CLI), "api", "--port", "0"),
            env=service,
            cwd=directory,
            stdout=output,
            stderr=logs,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 45
            while process.poll() is None and time.monotonic() < deadline:
                for line in path.read_bytes().split(b"\n")[:-1]:
                    record = parse_json_object(json.loads(line))
                    port = record.get("port")
                    if record.get("event") == "api.serving_bound" and isinstance(
                        port, int
                    ):
                        access = dict(
                            item.split("=", 1)
                            for item in credentials.read_text().splitlines()
                        )
                        if restart and output.tell():
                            raise RuntimeError("unexpected bootstrap on restart")
                        yield {
                            **environment(),
                            "KORA_URL": f"http://127.0.0.1:{port}",
                            "KORA_TOKEN": access["KORA_TOKEN"],
                            "KORA_NAMESPACE": "default",
                        }
                        return
                time.sleep(0.1)
            raise RuntimeError("the installed service did not start")
        finally:
            if process.poll() is None:
                process.terminate()
            if process.wait(timeout=45):
                raise RuntimeError("the installed service did not exit cleanly")


def execute(
    settings: LiveSettings, env: dict[str, str], version: str, index: int
) -> RunResult:
    directory = settings.directory
    args = [
        "trigger",
        "feedback",
        "--graph-version",
        version,
        "--json",
        "--idempotency-key",
        f"feedback-{index}",
    ]
    for key, text in enumerate(MESSAGES[index], 1):
        args.extend(("--param", f"M{key}=" + json.dumps(text)))
    accepted = AcceptedRun.model_validate(cli(directory, env, *args))
    run = accepted.run_id
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        events = RunEventPage.model_validate(
            cli(directory, env, "events", run, "--json")
        )
        if any(event.kind == "run.failed" for event in events.items):
            raise RuntimeError(f"failed run {run}")
        if any(event.kind == "run.succeeded" for event in events.items):
            break
        time.sleep(0.5)
    else:
        raise RuntimeError(f"no terminal event for {run}")
    result = RunResult.model_validate(cli(directory, env, "result", run, "--json"))
    expected = {f"M{j + 1}": ("delivery", "billing")[(j + index) % 2] for j in range(4)}
    if (
        accepted.graph_version_id != version
        or result.graph_version_id != version
        or result.run_id != run
        or result.node_path != "triage"
        or result.output != expected
        or not result.usage
        or any(not valid_usage(row, settings.harness) for row in result.usage)
    ):
        raise RuntimeError(f"inconsistent run {run}")
    return result


def setup(example: Path) -> tuple[LiveSettings, JsonObject]:
    settings = parse_settings(sys.argv[1:])
    os.umask(0o077)
    directory = settings.directory
    directory.mkdir(mode=0o700)
    if settings.harness is not Harness.CODEX:
        source = settings.source(example)
        example = directory / "graph.py"
        example.write_text(source)
    compiled = cli(
        directory, environment(), "compile", str(example), "--format", "json"
    )
    return settings, compiled


def main() -> None:
    settings, compiled = setup(GRAPH)
    directory = settings.directory
    document = directory / "feedback.json"
    document.write_text(json.dumps(compiled))
    with serving(settings, restart=False) as env:
        deploy = DeployResponse.model_validate(
            cli(directory, env, "deploy", str(document), "--json")
        )
        results = [execute(settings, env, deploy.graph_version_id, i) for i in range(2)]
    if (
        results[0].run_id == results[1].run_id
        or results[0].attempt_id == results[1].attempt_id
    ):
        raise RuntimeError("runs shared an identity")
    with serving(settings, restart=True) as env:
        for result in results:
            stored = cli(directory, env, "result", result.run_id, "--json")
            if RunResult.model_validate(stored) != result:
                raise RuntimeError("saved result changed after restart")
    sys.stdout.write(json.dumps([r.model_dump(mode="json") for r in results]) + "\n")


if __name__ == "__main__":
    main()
