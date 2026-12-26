from pathlib import Path
from typing import Literal

import pytest

from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.coding import CodingProject
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child

REVISION = "0123456789abcdef" * 2 + "01234567"
OPTIONS: JsonObject = {
    "repo": "frontend",
    "rev": REVISION,
    "images": ["layout.png"],
    "skills": [".agents/skills/style/SKILL.md"],
    "mcp": True,
}


def graph_source(harness: str, options: JsonObject | None) -> str:
    declaration = ""
    if options is not None:
        fields = ", ".join(f"{key}={value!r}" for key, value in options.items())
        declaration = f"\n        coding=Coding({fields}),"
    return f"""from pydantic import BaseModel

from kora.dsl import PARAMS, Coding, Harness, Input, Runtime, graph, node


class Status(BaseModel):
    tested: bool


@graph(namespace="default", runtime=Runtime.LOCAL)
def repair() -> None:
    change = node.agent(
        "change",
        harness=Harness.{harness.upper()},{declaration}
        prompt="Fix the layout, build the app and run the tests.",
        inputs=[Input("data", PARAMS)],
        output_schema=Status,
    )
"""


@pytest.mark.parametrize("harness", ["codex", "pi"])
def test_coding_requires_matching_personal_owner_settings(
    tmp_path: Path, harness: Literal["codex", "pi"]
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source(harness, OPTIONS))
    project = CodingProject("frontend", REVISION, True)
    selection = DeploymentSelection(
        harness, UNENFORCED, personal=True, coding_projects=(project,)
    )
    refused = (
        DeploymentSelection(harness, UNENFORCED),
        DeploymentSelection(harness, UNENFORCED, personal=True),
        DeploymentSelection(
            harness, UNENFORCED, team_agent=True, coding_projects=(project,)
        ),
        *(
            DeploymentSelection(
                harness, UNENFORCED, personal=True, coding_projects=(wrong,)
            )
            for wrong in (
                CodingProject("other", REVISION, True),
                CodingProject("frontend", "a" * 40, True),
                CodingProject("frontend", REVISION, False),
            )
        ),
    )

    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    doc = GraphDocument.model_validate(compiled.document)
    config = child(compiled.document, "graph", "nodes", "change", "config")
    allowed = check_deployment_document(doc, selection, DEFAULT_POLICY)
    rejected = [
        check_deployment_document(doc, entry, DEFAULT_POLICY) for entry in refused
    ]

    assert allowed.deployable
    assert all(not item.deployable for item in rejected)
    assert config["workspace"] == {"repo": "frontend", "rev": REVISION}
    assert config["coding"] == {"images": ["layout.png"], "mcp": True}
    assert config["skills"] == [".agents/skills/style/SKILL.md"]


@pytest.mark.parametrize(
    "changes",
    [
        {"repo": "local"},
        {"repo": "/private"},
        {"rev": "main"},
        {"rev": "3a295ac"},
        {"images": ["../screenshot.png"]},
        {"images": ["file:///tmp/test.png"]},
        {"images": ["bad.bmp"]},
        {"images": [1]},
        {"images": [f"{idx}.png" for idx in range(5)]},
        {"images": ["one.png", "one.png"]},
        {"skills": ["foo.md"]},
        {"skills": [".git/SKILL.md"]},
        {"skills": ["SKILL.md", "SKILL.md"]},
        {"mcp": 1},
        {"mcp_servers": {}},
    ],
)
def test_invalid_coding_options_are_source_errors(
    tmp_path: Path, changes: JsonObject
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source("pi", OPTIONS | changes))

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize(
    "argument",
    [
        f'{{"repo": "frontend", "rev": "{REVISION}"}}',
        f'Coding("frontend", "{REVISION}")',
        'Coding(repo="frontend")',
        f'Coding(repo="frontend", rev="{REVISION}", mcp=True, mcp=False)',
        f'Coding(repo="frontend", rev="{REVISION}", images=get_images())',
        f'Coding(repo="frontend", rev="{REVISION}", **{{}})',
    ],
)
def test_coding_requires_an_explicit_static_declaration(
    tmp_path: Path, argument: str
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source("codex", {}).replace("Coding()", argument))

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize("field", ["tool_policy", "network_policy", "env", "hooks"])
def test_raw_ir_cannot_enlarge_coding_rights(tmp_path: Path, field: str) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source("codex", OPTIONS))
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    child(raw, "graph", "nodes", "change", "config")[field] = {}
    project = CodingProject("frontend", REVISION, True)
    selection = DeploymentSelection(
        "codex", UNENFORCED, personal=True, coding_projects=(project,)
    )

    checked = check_deployment_document(
        GraphDocument.model_validate(raw), selection, DEFAULT_POLICY
    )

    assert not checked.deployable
