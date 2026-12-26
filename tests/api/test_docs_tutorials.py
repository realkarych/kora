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

GUIDES = Path(__file__).resolve().parents[2] / "docs/src/content/docs"


def tutorial_commands(page: str, directory: Path) -> list[list[str]]:
    markdown = (GUIDES / f"{page}.md").read_text(encoding="utf-8")
    blocks = FENCE.findall(markdown)
    (source,) = [code for kind, code in blocks if kind == "python"]
    graph = directory / "graph.py"
    graph.write_text(source, encoding="utf-8")
    commands: list[list[str]] = []
    for kind, code in blocks:
        if kind != "sh":
            continue
        for line in code.replace("\\\n", "").splitlines():
            if line.startswith("kora run graph.py "):
                commands.append(["run", str(graph), *shlex.split(line)[3:]])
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
