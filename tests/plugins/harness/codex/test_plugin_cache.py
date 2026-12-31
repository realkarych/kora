import json
import os
import traceback
from pathlib import Path

import pytest

from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure, ChatGPTRefused
from kora.plugins.harness.codex.plugin_cache import cached_servers
from tests.plugins.harness.codex.test_selected_startup import PRIVATE_CANARY

VERSION = "26.1.2"
PACKAGE = Path("plugins/cache/remote/sample") / VERSION


def install(home: Path, manifest: dict[str, object]) -> Path:
    root = home / PACKAGE
    directory = root / ".codex-plugin"
    directory.mkdir(parents=True)
    (directory / "plugin.json").write_text(json.dumps({"name": "sample", **manifest}))
    return root


@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize("source", ["inline", "file", "implicit"])
def test_installed_server_names_only(
    tmp_path: Path, source: str, wrapped: bool
) -> None:
    tools = {"one": {"command": PRIVATE_CANARY}, "two": {"url": PRIVATE_CANARY}}
    data = {"mcpServers": tools} if wrapped else tools
    manifest: dict[str, object] = {}
    if source == "inline":
        manifest["mcpServers"] = data
    if source == "file":
        manifest["mcpServers"] = "./config/servers.json"
    root = install(tmp_path, manifest)
    (root / ".mcp.json").write_text(
        json.dumps(data if source == "implicit" else {"unused": {}})
    )
    if source == "file":
        (root / "config").mkdir()
        (root / "config/servers.json").write_text(json.dumps(data))

    result = cached_servers(tmp_path, "remote", "sample", VERSION)

    assert result == ["one", "two"]


def test_plugin_without_server_definitions(tmp_path: Path) -> None:
    install(tmp_path, {})

    result = cached_servers(tmp_path, "remote", "sample", VERSION)

    assert result == []


@pytest.mark.parametrize("layout", [".codex-plugin", ".claude-plugin"])
@pytest.mark.parametrize("folder", [VERSION, "build-123"])
def test_cache_uses_one_verified_manifest(
    tmp_path: Path, layout: str, folder: str
) -> None:
    root = install(tmp_path, {"version": VERSION, "mcpServers": {"local": {}}})
    if layout != ".codex-plugin":
        (root / ".codex-plugin").rename(root / layout)
    if folder != VERSION:
        root.rename(root.with_name(folder))

    result = cached_servers(tmp_path, "remote", "sample", VERSION)

    assert result == ["local"]


@pytest.mark.parametrize(
    "fault",
    [
        "dual",
        "empty_primary",
        "bad_primary",
        "linked_primary",
        "linked_fallback",
        "bad_fallback",
        "wrong_version",
        "multiple_builds",
        "unversioned_build",
        "linked_build",
    ],
)
def test_cache_refuses_ambiguous_or_unverified_manifests(
    tmp_path: Path, fault: str
) -> None:
    version = "other" if fault == "wrong_version" else VERSION
    root = install(
        tmp_path, {} if fault == "unversioned_build" else {"version": version}
    )
    primary = root / ".codex-plugin"
    alternate = primary.rename(root / ".claude-plugin")
    if fault in ("dual", "empty_primary", "bad_primary"):
        primary.mkdir()
        if fault != "empty_primary":
            contents = (
                (alternate / "plugin.json").read_text() if fault == "dual" else "{"
            )
            (primary / "plugin.json").write_text(contents)
    elif fault == "linked_primary":
        primary.symlink_to(alternate, target_is_directory=True)
    elif fault == "linked_fallback":
        alternate.symlink_to(
            alternate.rename(tmp_path / "external"), target_is_directory=True
        )
    elif fault == "bad_fallback":
        (alternate / "plugin.json").write_text("{")
    elif fault in ("multiple_builds", "unversioned_build"):
        root.rename(root.with_name("build-1"))
        if fault == "multiple_builds":
            root.with_name("build-2").mkdir()
    elif fault == "linked_build":
        root.with_name("build-1").symlink_to(
            root.rename(tmp_path / "other"), target_is_directory=True
        )

    with pytest.raises(ChatGPTRefused) as refused:
        cached_servers(tmp_path, "remote", "sample", VERSION)

    assert refused.value.reason is ChatGPTFailure.TOOLS


@pytest.mark.parametrize(
    "fault",
    [
        "missing_version",
        "invalid_version",
        "directory_link",
        "directory_mode",
        "file_link",
        "hard_link",
        "mode",
        "oversize",
        "duplicate",
        "invalid_name",
        "absolute",
        "parent",
        "missing",
        "type",
        "malformed",
        "server",
    ],
)
def test_invalid_cache_is_refused_without_content(tmp_path: Path, fault: str) -> None:
    data = json.dumps({"mcpServers": {"echo": {"command": PRIVATE_CANARY}}})
    outside = tmp_path / "outside.json"
    outside.write_text(data)
    version = {"missing_version": None, "invalid_version": "../sample"}.get(
        fault, VERSION
    )
    source: object = {
        "absolute": str(outside),
        "parent": "../../../../../outside.json",
        "missing": "absent.json",
        "type": list[str](),
    }.get(fault, "./.mcp.json")
    name = "another" if fault == "invalid_name" else "sample"
    root = install(tmp_path, {"name": name, "mcpServers": source})
    target = root / ".mcp.json"
    if fault == "directory_link":
        actual = root.rename(tmp_path / "linked")
        root.symlink_to(actual, target_is_directory=True)
    if fault == "directory_mode":
        root.chmod(0o777)
    if fault == "file_link":
        target.symlink_to(outside)
    elif fault == "hard_link":
        os.link(outside, target)
    else:
        payload = {
            "oversize": data + (" " * (1 << 20)),
            "duplicate": '{"echo":{},"echo":{}}',
            "malformed": PRIVATE_CANARY,
            "server": '{"mcpServers":{"name":false}}',
        }.get(fault, data)
        target.write_text(payload)
    if fault == "mode":
        target.chmod(0o666)

    with pytest.raises(ChatGPTRefused) as refused:
        cached_servers(tmp_path, "remote", "sample", version)

    assert refused.value.reason is ChatGPTFailure.TOOLS
    assert PRIVATE_CANARY not in "".join(traceback.format_exception(refused.value))
