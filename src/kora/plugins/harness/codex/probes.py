import json
import os
import shutil
import stat
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from kora.ir.agent_workspace import PersonalHarness
from kora.ir.vcs_ref_json import unique_object
from kora.protocols.personal_capabilities import (
    NO_REQUIREMENTS,
    CapabilityReport,
    CapabilityRequirements,
)

_CONFIG_LIMIT = 1 << 20
_MEDIA_TOOLS = ("ffmpeg", "ffprobe")


def _table(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("invalid_table")
    return cast(dict[str, object], value)


def _flag(table: dict[str, object], name: str, default: bool) -> bool:
    value = table.get(name, default)
    if not isinstance(value, bool):
        raise ValueError("invalid_flag")
    return value


def _read(path: Path) -> dict[str, object]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o022
        ):
            raise ValueError("unsafe_config")
        data = os.read(fd, _CONFIG_LIMIT + 1)
        if len(data) != info.st_size:
            raise ValueError("config_size")
    finally:
        os.close(fd)
    if len(data) > _CONFIG_LIMIT:
        raise ValueError("oversized_config")
    if path.suffix == ".toml":
        return tomllib.loads(data.decode("utf-8"))
    return _table(json.loads(data, object_pairs_hook=unique_object))


def _installed(command: str, path: str) -> bool:
    if not command or ("/" in command and not Path(command).is_absolute()):
        return False
    return shutil.which(command, path=path) is not None


def _available(server: dict[str, object], path: str) -> bool:
    command, url = server.get("command"), server.get("url")
    if isinstance(command, str) and url is None:
        return _installed(command, path)
    if isinstance(url, str) and command is None:
        endpoint = urlsplit(url)
        return (
            endpoint.scheme in ("https", "http")
            and bool(endpoint.hostname)
            and endpoint.port != 0
            and url.isprintable()
            and not any(char.isspace() for char in url)
        )
    return False


def _configuration(
    harness: PersonalHarness, home: Path
) -> tuple[dict[str, object], set[str]]:
    if harness == "codex":
        config = _read(home / ".codex/config.toml")
        servers = _table(config.get("mcp_servers", {}))
        for value in servers.values():
            server = _table(value)
            _flag(server, "enabled", True)
            _flag(server, "required", False)
        plugins = _table(config.get("plugins", {}))
        enabled = {
            name
            for name, value in plugins.items()
            if _flag(_table(value), "enabled", False)
        }
        features = _table(config.get("features", {}))
        return servers, enabled if _flag(features, "plugins", True) else set()
    root = home / (".claude" if harness == "claude" else ".pi/agent")
    config = _read(root / "mcp.json")
    servers = _table(config.get("mcpServers", config.get("mcp_servers", {})))
    settings = _read(root / "settings.json")
    plugins = _table(settings.get("enabledPlugins", settings.get("plugins", {})))
    return servers, {
        name
        for name, value in plugins.items()
        if value is True
        or (
            isinstance(value, dict)
            and cast(dict[str, object], value).get("enabled") is True
        )
    }


def probe_capabilities(
    harness: PersonalHarness,
    environment: Mapping[str, str],
    requirements: CapabilityRequirements = NO_REQUIREMENTS,
) -> CapabilityReport:
    """Inspect user configuration and local executables without starting tools."""
    home = Path(environment.get("HOME", ""))
    if not home.is_absolute():
        return CapabilityReport(invalid_config=True)
    path = os.pathsep.join(
        entry
        for entry in environment.get("PATH", os.defpath).split(os.pathsep)
        if Path(entry).is_absolute()
    )
    try:
        configured, plugins = _configuration(harness, home)
        servers: set[str] = set()
        requested = set(requirements.mcp_servers)
        unavailable = set(requested)
        for name, value in configured.items():
            server = _table(value)
            if (
                server.get("enabled", True) is not True
                or server.get("disabled") is True
            ):
                continue
            if harness == "codex" and name == "codex_apps":
                if not requested and server.get("required") is True:
                    unavailable.add(name)
                continue
            if server.get("required") is True and (
                harness != "codex" or not requested or name in requested
            ):
                unavailable.add(name)
            servers.add(name)
            if name in unavailable and _available(server, path):
                unavailable.remove(name)
        media = tuple(tool for tool in _MEDIA_TOOLS if _installed(tool, path))
        missing = {
            tool for tool in requirements.media_tools if not _installed(tool, path)
        }
    except (OSError, ValueError, RecursionError):
        return CapabilityReport(invalid_config=True)
    return CapabilityReport(
        plugins=len(plugins),
        mcp_servers=len(servers),
        media_tools=media,
        missing_plugins=len(set(requirements.plugins) - plugins),
        missing_mcp_servers=len(unavailable),
        missing_media_tools=len(missing),
    )
