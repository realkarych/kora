import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure, ChatGPTRefused
from kora.plugins.harness.codex.plugin_cache import cached_servers
from kora.plugins.harness.codex.selected_startup import fields

SERVER_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
SERVER_LIMIT = 128


def _entries(value: object) -> list[object]:
    if not isinstance(value, list) or len(cast(list[object], value)) > SERVER_LIMIT:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return cast(list[object], value)


def _name(value: object) -> str:
    if not isinstance(value, str) or not SERVER_NAME.fullmatch(value):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return value


def _complete(response: dict[str, object]) -> None:
    if (
        response.get("nextCursor") is not None
        or response.get("marketplaceLoadErrors", []) != []
        or response.get("errors", []) != []
        or response.get("error") is not None
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)


@dataclass(frozen=True, repr=False)
class _Plugin:
    name: str
    marketplace: str
    path: str | None
    version: str | None


def _installed(response: dict[str, object]) -> dict[str, _Plugin]:
    _complete(response)
    plugins: dict[str, _Plugin] = {}
    seen: set[str] = set()
    for entry in _entries(response.get("marketplaces")):
        market = fields(entry)
        _complete(market)
        marketplace = _name(market.get("name"))
        path = market.get("path")
        if path is not None and (
            not isinstance(path, str)
            or not path.isprintable()
            or not Path(path).is_absolute()
            or ".." in Path(path).parts
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        for raw in _entries(market.get("plugins")):
            summary = fields(raw)
            name = _name(summary.get("name"))
            identity = f"{name}@{marketplace}"
            if (
                summary.get("id") != identity
                or len(identity) > 256
                or identity in seen
                or len(seen) >= SERVER_LIMIT
                or not isinstance(summary.get("enabled"), bool)
                or not isinstance(summary.get("installed"), bool)
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            seen.add(identity)
            if not summary["enabled"]:
                continue
            version = summary.get("localVersion")
            if not summary["installed"] or (
                version is not None and (not isinstance(version, str) or not version)
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            plugins[identity] = _Plugin(name, marketplace, path, version)
    return plugins


def _unavailable(configured: object, installed: dict[str, _Plugin]) -> frozenset[str]:
    config = fields(configured)
    if not isinstance(configured, dict) or len(config) > SERVER_LIMIT:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    unavailable: set[str] = set()
    for identity, settings in config.items():
        enabled = fields(settings).get("enabled", True)
        if (
            not isinstance(settings, dict)
            or not isinstance(enabled, bool)
            or (not enabled and identity in installed)
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        if enabled and identity not in installed:
            if len(identity) > 256 or not re.fullmatch(
                r"[A-Za-z0-9_-]+@[A-Za-z0-9_-]+", identity
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            unavailable.add(identity)
    return frozenset(unavailable)


@dataclass(frozen=True, repr=False)
class PluginInventory:
    servers: dict[str, str]
    unavailable: frozenset[str]


async def plugin_servers(
    call: Callable[[str, dict[str, object]], Awaitable[dict[str, object]]],
    configured: object,
    home: Path,
) -> PluginInventory:
    installed = _installed(await call("plugin/installed", {"cwds": []}))
    unavailable = _unavailable(configured, installed)
    servers: dict[str, str] = {}
    for identity, plugin in installed.items():
        declared: list[object] | None = None
        if plugin.path is not None:
            response = await call(
                "plugin/read",
                {"pluginName": plugin.name, "marketplacePath": plugin.path},
            )
            _complete(response)
            detail = fields(response.get("plugin"))
            _complete(detail)
            summary = fields(detail.get("summary"))
            if (
                detail.get("marketplaceName") != plugin.marketplace
                or detail.get("marketplacePath") != plugin.path
                or summary.get("id") != identity
                or summary.get("name") != plugin.name
                or summary.get("enabled") is not True
                or summary.get("installed") is not True
                or summary.get("localVersion") != plugin.version
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            declared = _entries(detail.get("mcpServers"))
        if declared is None or plugin.version is not None:
            cached = await asyncio.to_thread(
                cached_servers, home, plugin.marketplace, plugin.name, plugin.version
            )
            if declared is not None and sorted(_name(n) for n in declared) != sorted(
                cached
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            declared = _entries(cached)
        for raw in declared:
            name = _name(raw)
            if name in servers or len(servers) >= SERVER_LIMIT:
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            servers[name] = identity
    return PluginInventory(servers, unavailable)
