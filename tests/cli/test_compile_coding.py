from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.agent_workspace import RepositoryGrant
from kora.ir.config import AgentConfig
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
        declaration = f"\n        {fields},"
    return f"""from pydantic import BaseModel

from kora.graph import PARAMS, Harness, Input, Runtime, graph, node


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


@pytest.mark.parametrize("trust", [False, True])
def test_worktree_agent_explains_why_repository_trust_is_not_an_option(
    tmp_path: Path, trust: bool
) -> None:
    source = tmp_path / "check.py"
    options: JsonObject = {"repo": "reports", "rev": REVISION, "mcp": False}
    source.write_text(graph_source("claude", options | {"trust_repo_config": trust}))
    valid = tmp_path / "valid.py"
    valid.write_text(graph_source("claude", options))

    rejected = compile_graph(source)
    accepted = compile_graph(valid)

    assert isinstance(rejected, CompileFindings)
    (finding,) = rejected.diagnostics.errors
    assert finding.code == "DSL011"
    assert finding.hint is not None
    assert "Omit trust_repo_config" in finding.hint
    assert "VcsRef" in finding.hint
    assert isinstance(accepted, CompiledGraph)


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_coding_requires_matching_personal_owner_settings(
    tmp_path: Path, harness: Literal["codex", "pi", "claude"]
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source(harness, OPTIONS))
    project = RepositoryGrant("frontend", REVISION, True)
    selection = DeploymentSelection(
        harness, UNENFORCED, personal=True, repository_grants=(project,)
    )
    refused = (
        DeploymentSelection(harness, UNENFORCED),
        DeploymentSelection(harness, UNENFORCED, personal=True),
        DeploymentSelection(
            harness, UNENFORCED, team_agent=True, repository_grants=(project,)
        ),
        *(
            DeploymentSelection(
                harness, UNENFORCED, personal=True, repository_grants=(wrong,)
            )
            for wrong in (
                RepositoryGrant("other", REVISION, True),
                RepositoryGrant("frontend", "a" * 40, True),
                RepositoryGrant("frontend", REVISION, False),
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
    assert "coding" not in config
    assert config["images"] == ["layout.png"]
    assert config["mcp"] is True
    assert config["skills"] == [".agents/skills/style/SKILL.md"]


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_plain_repository_requires_a_grant_even_without_attachments(
    tmp_path: Path, harness: Literal["codex", "pi", "claude"]
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source(harness, {"repo": "frontend", "rev": REVISION}))
    personal = DeploymentSelection(harness, UNENFORCED, personal=True)
    registered = DeploymentSelection(
        harness,
        UNENFORCED,
        personal=True,
        repository_grants=(RepositoryGrant("frontend", REVISION, False),),
    )

    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)
    refused = check_deployment_document(document, personal, DEFAULT_POLICY)
    approved = check_deployment_document(document, registered, DEFAULT_POLICY)

    assert not refused.deployable
    assert approved.deployable
    assert child(
        compiled.document, "graph", "nodes", "change", "config", "workspace"
    ) == {"repo": "frontend", "rev": REVISION}


@pytest.mark.parametrize("other", ["main", "HEAD"])
def test_live_ref_grants_require_one_ref_per_repo(tmp_path: Path, other: str) -> None:
    source = tmp_path / "graph.py"
    source.write_text(
        graph_source("codex", {"repo": "frontend", "rev": "main"})
        + f"""
    review = node.agent(
        "review", harness=Harness.CODEX, prompt="Review the patch",
        inputs=[Input("draft", change.summary)],
        repo="frontend", rev={other!r}, output_schema=Status,
    )
"""
    )
    project = RepositoryGrant("frontend", REVISION, False, ("main", "HEAD"))
    selection = DeploymentSelection(
        "codex", UNENFORCED, personal=True, repository_grants=(project,)
    )
    exact = DeploymentSelection(
        "codex",
        UNENFORCED,
        personal=True,
        repository_grants=(RepositoryGrant("frontend", REVISION, False),),
    )
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph), compiled
    document = GraphDocument.model_validate(compiled.document)

    checked = check_deployment_document(document, selection, DEFAULT_POLICY)
    refused = check_deployment_document(document, exact, DEFAULT_POLICY)

    assert not refused.deployable
    assert checked.deployable == (other == "main")
    if other != "main":
        assert any(
            "one revision per repository" in error.message
            for error in checked.diagnostics.errors
        )


def test_empty_options_keep_the_scratch_workspace(tmp_path: Path) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source("pi", {"images": [], "skills": [], "mcp": False}))

    compiled = compile_graph(source)

    assert isinstance(compiled, CompiledGraph)
    config = child(compiled.document, "graph", "nodes", "change", "config")
    assert config["workspace"] == {"repo": "local"}
    assert not config.keys() & {"coding", "mcp", "images", "skills"}


@pytest.mark.parametrize(
    "changes",
    [
        {"repo": "local"},
        {"repo": "/private"},
        {"rev": "main..other"},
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
        f'coding=Coding(repo="frontend", rev="{REVISION}")',
        'repo="frontend"',
        f'rev="{REVISION}"',
        "mcp=True",
        'images=["layout.png"]',
        'skills=["SKILL.md"]',
        f'repo="frontend", rev="{REVISION}", mcp=True, mcp=False',
        f'repo="frontend", rev="{REVISION}", images=get_images()',
        f'repo="frontend", rev="{REVISION}", **{{}}',
    ],
)
def test_coding_requires_an_explicit_static_declaration(
    tmp_path: Path, argument: str
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(
        graph_source("codex", None).replace(
            "Harness.CODEX,", f"Harness.CODEX, {argument},"
        )
    )

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("coding", {"mcp": True}, "ir_record_field_unknown"),
        ("mcp", 1, "bool_type"),
        ("images", ["file.png"] * 5, "too_long"),
        ("skills", ["SKILL.md", "SKILL.md"], "ir_skills_unique"),
    ],
)
def test_raw_ir_rejects_invalid_agent_fields(
    field: str, value: object, reason: str
) -> None:
    config = {
        "harness": "pi",
        "prompt": "Check the change",
        "workspace": {"repo": "frontend", "rev": REVISION},
        field: value,
    }

    with pytest.raises(ValidationError) as failure:
        AgentConfig.model_validate(config)

    assert [error["type"] for error in failure.value.errors()] == [reason]


@pytest.mark.parametrize("field", ["tool_policy", "network_policy", "env", "hooks"])
def test_raw_ir_cannot_enlarge_coding_rights(tmp_path: Path, field: str) -> None:
    source = tmp_path / "graph.py"
    source.write_text(graph_source("codex", OPTIONS))
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    child(raw, "graph", "nodes", "change", "config")[field] = {}
    project = RepositoryGrant("frontend", REVISION, True)
    selection = DeploymentSelection(
        "codex", UNENFORCED, personal=True, repository_grants=(project,)
    )

    checked = check_deployment_document(
        GraphDocument.model_validate(raw), selection, DEFAULT_POLICY
    )

    assert not checked.deployable
