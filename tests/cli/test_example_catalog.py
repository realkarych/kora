import json
import shlex
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.models.run_result import RunResult
from scripts.ci.check_docs import FENCE, check_examples
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_readme_examples import joined, personal

__all__ = ["api_capture", "preparer", "storage_dir"]

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs/src/content/docs"
EXAMPLES = ROOT / "examples"
CHECKOUT = {
    "job": "e2e-checkout",
    "log": (
        "FAILED tests/test_checkout.py::test_order_ready_banner - "
        "AssertionError: expected ready, got pending"
    ),
}


def commands(page: Path, example: str) -> list[list[str]]:
    graph = EXAMPLES / example / "graph.py"
    runs: list[list[str]] = []
    for kind, code in FENCE.findall(page.read_text(encoding="utf-8")):
        if kind != "sh" or not code.startswith("kora run "):
            continue
        args = shlex.split(joined(code))
        if ROOT / args[2] == graph:
            runs.append(["run", str(graph), *args[3:]])
    return runs


@pytest.mark.asyncio
async def test_catalog_decisions_replay_from_the_guides(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    guide = GUIDES / "examples.md"
    check_examples(guide, GUIDES / "ru/examples.md")
    source = EXAMPLES / "ci-decision"
    starts = commands(source / "README.md", source.name)
    retries = commands(guide, source.name)
    cases = TypeAdapter(list[dict[str, dict[str, str]]]).validate_json(
        (source / "cases.json").read_bytes()
    )
    controls = cases[1:3]
    params = [CHECKOUT, *(case["params"] for case in controls)]
    expected = [
        {
            "next_action": "inspect_test",
            "quote": "AssertionError: expected ready, got pending",
        },
        *(case["expected"] for case in controls),
    ]
    answers = [json.dumps(answer) for answer in expected]

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        runs = [RunResult.model_validate_json(await app.cli(*args)) for args in starts]
        replay = [
            RunResult.model_validate_json(await app.cli(*args)) for args in retries
        ]
        saved = RunResult.model_validate_json(
            await app.cli("result", runs[0].run_id, "--json")
        )

    assert replay == runs
    assert saved == runs[0]
    assert len({run.run_id for run in runs}) == 3
    assert len({run.graph_version_id for run in runs}) == 1
    assert all(run.node_path == "triage" for run in runs)
    assert [run.output for run in runs] == expected
    assert len(app.turns) == 3
    assert [app.delivered.get_nowait().params for _ in runs] == params


@pytest.mark.asyncio
async def test_catalog_triage_returns_an_unsupported_verdict(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    (start,) = commands(EXAMPLES / "README.md", "ci-triage")
    (retry,) = commands(GUIDES / "examples.md", "ci-triage")
    draft = {"cause": "infrastructure", "evidence": "Runner lost connection"}
    verdict = {"supported": False, "next_step": "Inspect the banner assertion."}

    async with (
        personal(
            storage_dir, api_capture, preparer, [json.dumps(draft), json.dumps(verdict)]
        ) as app,
        running_worker(app.service),
    ):
        result = RunResult.model_validate_json(await app.cli(*start))
        replay = RunResult.model_validate_json(await app.cli(*retry))

    assert result == replay
    assert result.node_path == "check_evidence"
    assert result.output == verdict
    assert len(app.turns) == 2
    assert app.delivered.get_nowait().params == CHECKOUT
    assert draft["evidence"] in app.turns[1]
