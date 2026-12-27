import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.graphs import OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from tests.api.deployment_cases import preparer
from tests.api.personal_dag_support import running_scenario
from tests.api.support import api_capture, storage_dir
from tests.api.test_compare_matches import deploy_request
from tests.cli.test_example_catalog import CHECKOUT
from tests.cli.test_rehearsal import OFFLINE
from tests.engine.graph_output_cases import child

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
GRAPH = EXAMPLES / "ci-decision/graph.py"


@pytest.fixture
def intake(tmp_path: Path) -> Path:
    directory = tmp_path / "ci-intake"
    directory.mkdir()
    for name in ("rehearse.py", "github.json", "ci.json"):
        shutil.copyfile(EXAMPLES / "ci-intake" / name, directory / name)
    (tmp_path / "ci-decision").mkdir()
    shutil.copyfile(GRAPH, tmp_path / "ci-decision/graph.py")
    return directory


def exercise(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", OFFLINE, directory / "rehearse.py"],
        env={"HOME": str(directory), "PATH": ""},
        cwd=directory,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def decisions(directory: Path) -> JsonObject:
    result = exercise(directory)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return ObjectReader(result.stdout, allow_whitespace=True).object()


def update(path: Path, fields: JsonObject) -> None:
    event = ObjectReader(path.read_text(), allow_whitespace=True).object()
    event.update(fields)
    path.write_text(json.dumps(event))


def test_only_one_request_and_one_diagnostic_survive_redelivery(intake: Path) -> None:
    update(intake / "ci.json", {"log": "Unverified text", "graph": "repair"})

    rows = decisions(intake)

    assert rows["label"] == {
        "outcome": "propose_request",
        "repository_id": 31,
        "issue_id": 51,
        "actor_id": 41,
        "run_id": 61,
        "attempt": 2,
        "head_sha": "a" * 40,
    }
    assert rows["direct_ci"] == {"outcome": "ci_decision", "params": CHECKOUT}
    assert rows["redelivery"] == rows["ci_replay"] == {"outcome": "replay"}
    assert rows["changed_delivery"] == {"outcome": "conflict"}
    assert rows["relabel"] == {"outcome": "already_requested"}
    for case in ("revoked", "closed", "removed", "unlinked", "wrong_app", "stale_ci"):
        assert rows[case] == {"outcome": "reject"}
    assert "time.sleep" not in str(rows)
    assert "Unverified text" not in str(rows)


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "opened"},
        {"label": {"name": "KORA-FIX"}},
        {"sender": {"id": 42, "type": "User"}, "can_request": True},
        {"sender": {"id": 41, "type": "Bot"}},
        {"repository": {"id": 32}},
        {"installation": {"id": 22}},
        {"issue": {"id": 51, "number": 17, "state": "open", "pull_request": {}}},
        {"issue": {"id": 51.0, "number": 17, "state": "open"}},
        {"issue": {"id": 52, "number": 17, "state": "open"}},
    ],
)
def test_issue_claims_cannot_replace_recorded_facts(
    intake: Path, fields: JsonObject
) -> None:
    update(intake / "github.json", fields)

    rows = decisions(intake)

    assert rows["label"] == rows["relabel"] == {"outcome": "reject"}
    assert rows["direct_ci"] == {"outcome": "ci_decision", "params": CHECKOUT}


@pytest.mark.parametrize(
    "fields",
    [
        {"repository_id": 32},
        {"head_sha": "b" * 40},
        {"attempt": True},
        {"run_id": 62},
        {"job": "another job"},
        {"conclusion": "success"},
    ],
)
def test_mismatched_ci_delivery_cannot_select_work(
    intake: Path, fields: JsonObject
) -> None:
    update(intake / "ci.json", fields)

    rows = decisions(intake)

    assert rows["direct_ci"] == rows["ci_replay"] == {"outcome": "reject"}


def test_invalid_recording_stops_without_echoing_input(intake: Path) -> None:
    (intake / "ci.json").write_text('{"job":"private text","job":"duplicate"}')

    result = exercise(intake)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "private text" not in result.stderr
    assert "Traceback" not in result.stderr


def test_incompatible_compiled_schema_blocks_diagnosis(intake: Path) -> None:
    graph = intake.parent / "ci-decision/graph.py"
    graph.write_text(GRAPH.read_text().replace("max_length=4096", "max_length=8"))

    rows = decisions(intake)

    assert rows["direct_ci"] == {"outcome": "reject"}


@pytest.mark.asyncio
async def test_direct_signal_reaches_only_the_published_diagnostic(
    intake: Path, storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    rows = await asyncio.to_thread(decisions, intake)
    params = child(rows, "direct_ci", "params")
    release = await deploy_request(GRAPH)
    instruction = child(release.ir, "graph", "nodes", "triage", "config")["prompt"]
    assert isinstance(instruction, str)
    step = instruction.splitlines()[0]
    answer: JsonObject = {
        "next_action": "inspect_test",
        "quote": "AssertionError: expected ready, got pending",
    }

    async with running_scenario(storage_dir, api_capture, preparer) as app:
        app.answers[step] = answer
        version = (
            await app.client.deploy("default", release)
        ).response.graph_version_id
        request = TriggerRequest(params=OpaqueObject(params), graph_version=version)
        first = await app.client.trigger("default", release.graph, request, "ci-61-2")
        claim = await asyncio.wait_for(app.delivered.get(), 40)
        replay = await app.client.trigger("default", release.graph, request, "ci-61-2")
        saved = await app.client.get_run_result("default", "run_" + claim.run_id)

    assert isinstance(first.response, AcceptedRun)
    assert replay.replayed
    assert replay.response == first.response
    assert saved.response.run_id == first.response.run_id
    assert saved.response.graph_version_id == version
    assert saved.response.output == answer
    assert claim.params == CHECKOUT
    assert app.prompts == {step: CHECKOUT}
