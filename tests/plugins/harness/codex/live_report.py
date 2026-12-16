import json
import os
import sys
import time
from pathlib import Path

from kora.ir.json import JsonObject
from kora.models.graphs import DeployResponse
from kora.models.run_events import RunEventPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun

if __package__ is None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from tests.plugins.harness.codex.live_graph import cli, environment, serving

GRAPH = Path(__file__).resolve().parents[4] / "examples" / "weekly-report" / "graph.py"


def messages(swapped: bool) -> list[dict[str, str]]:
    delivery = "The courier still hasn't delivered my parcel."
    billing = "My invoice has a duplicate charge."
    repeated, other = (billing, delivery) if swapped else (delivery, billing)
    return [
        {
            "id": f"M{i}",
            "customer_id": "C1",
            "text": f"Follow-up {i}. {repeated}",
        }
        for i in range(1, 31)
    ] + [
        {"id": "M31", "customer_id": "C2", "text": other},
        {"id": "M32", "customer_id": "C3", "text": other},
    ]


def expected_report(swapped: bool) -> JsonObject:
    return {
        "topics": [
            {
                "topic": "delivery" if swapped else "billing",
                "customers": 2,
                "message_ids": ["M31", "M32"],
            },
            {
                "topic": "billing" if swapped else "delivery",
                "customers": 1,
                "message_ids": [f"M{i}" for i in range(1, 31)],
            },
        ]
    }


def check_steps(events: RunEventPage, result: RunResult) -> None:
    nodes = [
        (event.node_instance_id, event.attempt_id)
        for event in events.items
        if event.kind == "node.succeeded"
    ]
    attempts = [
        (event.node_instance_id, event.attempt_id)
        for event in events.items
        if event.kind == "attempt.succeeded"
    ]
    if (
        any(event.run_id != result.run_id for event in events.items)
        or len(nodes) != 2
        or len(attempts) != 2
        or set(nodes) != set(attempts)
        or len({node for node, _ in nodes if node is not None}) != 2
        or len({attempt for _, attempt in nodes if attempt is not None}) != 2
        or f"att_{result.attempt_id}" not in {attempt for _, attempt in nodes}
    ):
        raise RuntimeError(f"inconsistent steps for {result.run_id}")


def execute(
    directory: Path, env: dict[str, str], version: str, *, swapped: bool
) -> RunResult:
    accepted = AcceptedRun.model_validate(
        cli(
            directory,
            env,
            "trigger",
            "weekly_report",
            "--graph-version",
            version,
            "--json",
            "--idempotency-key",
            "weekly-report-2" if swapped else "weekly-report-1",
            "--param",
            "messages=" + json.dumps(messages(swapped)),
        )
    )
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
    check_steps(events, result)
    if (
        accepted.graph_version_id != version
        or result.graph_version_id != version
        or result.run_id != run
        or result.node_path != "rank"
        or result.output != expected_report(swapped)
        or len(result.usage) != 1
        or result.usage[0].billing_class != "subscription"
        or result.usage[0].reported_usd is not None
        or result.usage[0].source
        or "output_tokens" not in result.usage[0].known_token_fields
        or result.usage[0].output_tokens == 0
    ):
        raise RuntimeError(f"inconsistent report or usage for {run}")
    return result


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("Expected a Codex binary and a new state directory.")
    os.umask(0o077)
    codex = Path(sys.argv[1]).absolute()
    directory = Path(sys.argv[2]).resolve()
    directory.mkdir(mode=0o700)
    compiled = cli(directory, environment(), "compile", str(GRAPH), "--format", "json")
    document = directory / "weekly_report.json"
    document.write_text(json.dumps(compiled))
    with serving(directory, codex, restart=False) as env:
        deploy = DeployResponse.model_validate(
            cli(directory, env, "deploy", str(document), "--json")
        )
        results = [
            execute(directory, env, deploy.graph_version_id, swapped=swapped)
            for swapped in (False, True)
        ]
    if (
        results[0].run_id == results[1].run_id
        or results[0].attempt_id == results[1].attempt_id
    ):
        raise RuntimeError("runs shared an identity")
    with serving(directory, codex, restart=True) as env:
        for result in results:
            stored = cli(directory, env, "result", result.run_id, "--json")
            if RunResult.model_validate(stored) != result:
                raise RuntimeError("saved report or usage changed after restart")
    sys.stdout.write(json.dumps([r.model_dump(mode="json") for r in results]) + "\n")


if __name__ == "__main__":
    main()
