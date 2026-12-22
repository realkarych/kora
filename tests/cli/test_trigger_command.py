import json
import os
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.models.runs import AcceptedRun
from tests.api.deployment_cases import (
    HARNESS,
    NAMESPACE,
    deployment_token,
    preparer,
    skeleton_ir,
    write_graph,
)
from tests.api.support import api_capture, application, deployment_services
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
async def test_cli_trigger(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    ir = skeleton_ir()
    child(ir, "graph")["params"] = {}
    graph = write_graph(tmp_path, "skeleton.ir.json", ir)
    malformed_operand = os.fsdecode(bytes([255]))

    async with running_app(app) as origin:
        environment = {"KORA_URL": origin, "KORA_TOKEN": token}
        deployed = await kora(["deploy", str(graph)], environment)
        machine = await kora(
            ["trigger", "skeleton", "--namespace", NAMESPACE, "--json"]
            + ["--idempotency-key", "cli-start"],
            environment,
        )
        parameterized = await kora(
            [
                "trigger",
                "skeleton",
                "--namespace",
                NAMESPACE,
                "--json",
                "--param",
                'text="private-params\\u0000"',
                "--param",
                "number=-0.0",
            ],
            environment,
        )
        malformed = await kora(
            ["trigger", "skeleton", "--param", "x=unquoted"], environment
        )
        human = await kora(
            ["trigger", "skeleton", "--idempotency-key", "cli-start"],
            environment | {"KORA_NAMESPACE": NAMESPACE, "KORA_LOG_LEVEL": "DEBUG"},
        )
        scoped = await kora(
            ["trigger", "skeleton", "--namespace", NAMESPACE]
            + ["--idempotency-key", "cli-start"],
            environment,
        )
        repeated = await kora(
            ["trigger", "skeleton", "--idempotency-key", "cli-start", "--json"],
            environment | {"KORA_NAMESPACE": NAMESPACE},
        )
        changed = await kora(
            ["trigger", "skeleton", "--idempotency-key", "cli-start"]
            + ["--allow-unenforced-secrets"],
            environment | {"KORA_NAMESPACE": NAMESPACE},
        )
        preferred = await kora(
            ["trigger", "skeleton", "--namespace", NAMESPACE, "--json"],
            environment | {"KORA_NAMESPACE": "elsewhere"},
        )
        dotted = await kora(
            ["trigger", "..", "--namespace", NAMESPACE, "--json"], environment
        )
        unconfigured = await kora(["trigger", "skeleton"], environment)
        invalid = await kora(
            ["trigger", "skeleton", "--namespace", "Not-A-Namespace"], environment
        )
        bad_namespace = await kora(
            ["trigger", "skeleton", "--namespace", malformed_operand], environment
        )
        bad_graph = await kora(
            ["trigger", malformed_operand, "--namespace", NAMESPACE], environment
        )
        bad_graph_json = await kora(
            ["trigger", malformed_operand, "--namespace", NAMESPACE, "--json"],
            environment,
        )
        bad_version = await kora(
            ["trigger", "skeleton", "--namespace", NAMESPACE]
            + ["--graph-version", "gv_1"],
            environment,
        )

    assert parameterized.code == 0
    assert (malformed.code, malformed.stdout) == (2, b"")
    parameter_run = AcceptedRun.model_validate_json(
        parameterized.stdout
    ).run_id.removeprefix("run_")
    saved = next(
        row
        for row in (await start_rows(database))["run_inputs"]
        if row["run_id"] == parameter_run
    )
    assert saved["params"] == b'{"number":-0.0,"text":"private-params\\u0000"}'
    assert b"private-params" not in parameterized.stderr
    accepted = AcceptedRun.model_validate_json(machine.stdout)
    assert (deployed.code, machine.code, human.code) == (0, 0, 0)
    assert repeated.stdout == machine.stdout
    assert scoped.code == 0
    assert scoped.stdout.decode().splitlines()[2::2] == [
        f"  kora events {accepted.run_id} --namespace {NAMESPACE}",
        f"  kora result {accepted.run_id} --namespace {NAMESPACE}",
    ]
    assert human.stdout.decode().strip() == (
        f"replayed run {accepted.run_id} "
        f"(graph version {accepted.graph_version_id}, existing run)\n"
        "Check progress\n"
        f"  kora events {accepted.run_id} --namespace {NAMESPACE}\n"
        "Read the result after the run succeeds\n"
        f"  kora result {accepted.run_id} --namespace {NAMESPACE}"
    )
    records = {str(record["event"]): record for record in human.records()}
    assert records["cli.trigger.finished"]["outcome"] == "ok"
    assert changed.code == 1
    assert changed.stdout == b""
    assert changed.stderr.startswith(b"kora: API004: ")
    assert preferred.code == 0
    assert AcceptedRun.model_validate_json(preferred.stdout).run_id != accepted.run_id
    assert dotted.code == 1
    details = json.loads(dotted.stdout)["error"]["details"]
    assert (details["reason"], details["outcome"]) == ("destination_policy", "not_sent")
    assert (unconfigured.code, unconfigured.stdout) == (78, b"")
    assert b"KORA_NAMESPACE: missing" in unconfigured.stderr
    assert (invalid.code, invalid.stdout) == (78, b"")
    assert b"--namespace: invalid" in invalid.stderr
    assert (bad_namespace.code, bad_namespace.stdout) == (78, b"")
    assert (
        bad_namespace.stderr
        == b"kora: invalid client configuration: --namespace: invalid\n"
    )
    assert (bad_graph.code, bad_graph.stdout) == (1, b"")
    assert (
        bad_graph.stderr
        == b"kora: CLT001: The API connection could not be established.\n"
    )
    assert (bad_graph_json.code, bad_graph_json.stderr) == (1, b"")
    assert bad_graph_json.stdout == dotted.stdout
    assert (bad_version.code, bad_version.stdout) == (2, b"")
    for private in (token.encode(), b"cli-start"):
        assert private not in human.stderr + machine.stderr + changed.stderr
