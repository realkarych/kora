from pathlib import Path
from typing import Literal

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.cli.test_compile_coding import graph_source
from tests.engine.graph_output_cases import child


def source(harness: str, options: str) -> str:
    return (
        graph_source(harness, None)
        .replace("Input, Runtime", "Input, MediaMode, Runtime")
        .replace('prompt="Fix', f'{options}, prompt="Fix')
    )


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_frames_are_portable_only_in_personal(
    tmp_path: Path, harness: Literal["codex", "pi", "claude"]
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        source(harness, 'media=["inputs.data.file"], media_mode=MediaMode.FRAMES')
    )
    personal = DeploymentSelection(harness, UNENFORCED, personal=True)
    team = DeploymentSelection(harness, UNENFORCED, team_agent=True)

    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    document = GraphDocument.model_validate(compiled.document)
    config = child(compiled.document, "graph", "nodes", "change", "config")
    allowed = check_deployment_document(document, personal, DEFAULT_POLICY)
    refused = check_deployment_document(document, team, DEFAULT_POLICY)

    assert config["media_mode"] == "frames"
    assert "media_provider" not in config
    assert allowed.deployable
    assert not refused.deployable


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_only_codex_supports_native_delivery(
    tmp_path: Path, harness: Literal["codex", "pi", "claude"]
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        source(
            harness,
            'media=["clip.webm"], media_mode=MediaMode.NATIVE, '
            'media_provider="video-understanding", mcp=True',
        )
    )
    personal = DeploymentSelection(harness, UNENFORCED, personal=True)

    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    document = GraphDocument.model_validate(compiled.document)
    config = child(compiled.document, "graph", "nodes", "change", "config")
    result = check_deployment_document(document, personal, DEFAULT_POLICY)

    assert config["media_mode"] == "native"
    assert config["media_provider"] == "video-understanding"
    assert result.deployable == (harness == "codex")


def test_unqualified_media_keeps_legacy_configuration(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        graph_source(
            "codex",
            {"media": ["a.wav", "b.mp4"], "mcp": True, "required_mcp": ["review"]},
        )
    )

    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    config = child(compiled.document, "graph", "nodes", "change", "config")

    assert "media_mode" not in config
    assert "media_provider" not in config
    assert config["media"] == ["a.wav", "b.mp4"]
    assert config["required_mcp"] == ["review"]


@pytest.mark.parametrize(
    "options",
    [
        'media_mode="frames", media=["a.mp4"]',
        "media_mode=MediaMode.FRAMES",
        'media_mode=MediaMode.FRAMES, media=["a.wav"]',
        'media_mode=MediaMode.FRAMES, media=["a.mp4", "b.webm"]',
        'media_mode=MediaMode.FRAMES, media=["inputs.absent.video"]',
        'media_mode=MediaMode.FRAMES, media=["a.mp4"], mcp=True',
        'media_mode=MediaMode.FRAMES, media=["a.mp4"], images=["photo.jpg"]',
        'media_mode=MediaMode.FRAMES, media=["a.mp4"], skills=["x/SKILL.md"]',
        'media_mode=MediaMode.FRAMES, media=["a.mp4"], media_provider="demo"',
        'media_mode=MediaMode.FRAMES, media=["a.mp4"], repo="app", rev="'
        + "a" * 40
        + '"',
        'media_provider="demo", media=["a.mp4"], mcp=True',
        'media_mode=MediaMode.NATIVE, media=["a.mp4"], mcp=True',
        'media_mode=MediaMode.NATIVE, media=["a.mp4"], media_provider="demo"',
        'media_mode=MediaMode.NATIVE, media=["a.mp4"], media_provider="../x", mcp=True',
        'media_mode=MediaMode.NATIVE, media=["a.mp4"], media_provider="demo", '
        'mcp=True, required_mcp=["demo"]',
    ],
)
def test_ambiguous_video_configuration_is_refused(tmp_path: Path, options: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source("codex", options))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
