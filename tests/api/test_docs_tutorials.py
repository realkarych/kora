import json
import shlex
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.models.run_result import RunResult
from scripts.ci.check_docs import FENCE
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_readme_examples import personal

__all__ = ["api_capture", "preparer", "storage_dir"]

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs/src/content/docs"
CI_DECISION = ROOT / "examples/ci-decision/graph.py"


def test_readme_shows_the_ci_decision_graph() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    canonical = CI_DECISION.read_text(encoding="utf-8")

    blocks = FENCE.findall(readme)
    (example,) = [code for kind, code in blocks if kind == "python"]
    (compile_command,) = [
        code
        for kind, code in blocks
        if kind == "sh" and code.startswith("kora compile ")
    ]

    assert example == canonical
    assert shlex.split(compile_command) == [
        "kora",
        "compile",
        CI_DECISION.relative_to(ROOT).as_posix(),
        "--format",
        "json",
    ]


def test_first_tutorial_examples_match_across_languages() -> None:
    english = (GUIDES / "first-graph.md").read_text(encoding="utf-8")
    russian = (GUIDES / "ru/first-graph.md").read_text(encoding="utf-8")

    english_blocks = FENCE.findall(english)
    russian_blocks = FENCE.findall(russian)

    assert english_blocks == russian_blocks
    assert len([code for kind, code in english_blocks if kind == "python"]) == 1


@pytest.mark.asyncio
async def test_readme_ci_decision_command_runs_and_replays_with_recorded_reply(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    blocks = FENCE.findall((ROOT / "README.md").read_text(encoding="utf-8"))
    (run,) = [
        code for kind, code in blocks if kind == "sh" and code.startswith("kora run ")
    ]
    (output,) = [code for kind, code in blocks if kind == "json"]
    args = shlex.split(run.replace("\\\n", ""))
    command = ["run", str(CI_DECISION), *args[3:]]
    expected = {
        "next_action": "inspect_test",
        "quote": "AssertionError: expected ready, got pending",
    }
    answers = [json.dumps(expected)]

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        saved = RunResult.model_validate_json(await app.cli(*command))
        replay = RunResult.model_validate_json(await app.cli(*command))
        (prompt,) = app.turns
        payload = json.loads(prompt.rsplit("\n", 1)[-1])

    assert args[:3] == ["kora", "run", CI_DECISION.relative_to(ROOT).as_posix()]
    assert replay == saved
    assert saved.node_path == "triage"
    assert saved.output == expected == json.loads(output)
    assert payload["job"] == "e2e-checkout"
    assert expected["quote"] in payload["log"]


def tutorial_commands(page: str, directory: Path) -> list[list[str]]:
    markdown = (GUIDES / f"{page}.md").read_text(encoding="utf-8")
    blocks = FENCE.findall(markdown)
    (source,) = [code for kind, code in blocks if kind == "python"]
    graph = directory / "graph.py"
    graph.write_text(source, encoding="utf-8")
    commands: list[list[str]] = []
    for kind, code in blocks:
        if kind == "sh" and code.startswith("kora run graph.py "):
            args = shlex.split(code.replace("\\\n", ""))
            commands.append(["run", str(graph), *args[3:]])
    return commands


@pytest.mark.asyncio
async def test_first_graph_replays_the_saved_answer_and_classifies_new_input(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    first, second = tutorial_commands("first-graph", tmp_path)
    answers = ['{"topic":"delivery"}', '{"topic":"billing"}']

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        saved = RunResult.model_validate_json(await app.cli(*first))
        replay = RunResult.model_validate_json(await app.cli(*first))
        changed = RunResult.model_validate_json(await app.cli(*second))

    assert replay == saved
    assert changed.run_id != saved.run_id
    assert changed.graph_version_id == saved.graph_version_id
    assert saved.output == {"topic": "delivery"}
    assert changed.output == {"topic": "billing"}
    assert len(app.turns) == 2


@pytest.mark.asyncio
async def test_branch_tutorial_joins_both_choices_after_one_agent_turn_each(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    single, multiple = tutorial_commands("graphs", tmp_path)
    answers = [json.dumps({"ids": ids}) for ids in (["T-101"], ["T-201", "T-202"])]

    async with (
        personal(storage_dir, api_capture, preparer, answers) as app,
        running_worker(app.service),
    ):
        match = RunResult.model_validate_json(await app.cli(*single))
        ambiguous = RunResult.model_validate_json(await app.cli(*multiple))

    assert match.node_path == ambiguous.node_path == "audit"
    assert match.output == {"action": "link"}
    assert ambiguous.output == {"action": "review"}
    assert len(app.turns) == 2
