import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

from kora.plugins.harness.codex.app_server_rpc import decode_object
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure, ChatGPTRefused
from kora.plugins.harness.codex.selected_startup import fields
from kora.runner.filesystem import FilesystemError, open_directory_component

_FILE_LIMIT = 1 << 20


def _directory(stack: ExitStack, parent: int, name: str) -> int:
    descriptor = open_directory_component(parent, name)
    stack.callback(os.close, descriptor)
    info = os.fstat(descriptor)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return descriptor


def _document(directory: int, name: str) -> dict[str, object]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(name, flags, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o022
            or not 0 < info.st_size <= _FILE_LIMIT
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        data = os.read(descriptor, info.st_size + 1)
    finally:
        os.close(descriptor)
    document = decode_object(data)
    if len(data) != info.st_size or document is None:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return document


def _servers(stack: ExitStack, root: int, manifest: dict[str, object]) -> list[str]:
    source = manifest.get("mcpServers")
    if source is None:
        try:
            config = _document(root, ".mcp.json")
        except FileNotFoundError:
            return []
    elif isinstance(source, str):
        path = Path(source)
        if (
            not source.isprintable()
            or path.is_absolute()
            or ".." in path.parts
            or not 1 <= len(path.parts) <= 16
            or not path.name.endswith(".json")
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        for component in path.parts[:-1]:
            root = _directory(stack, root, component)
        config = _document(root, path.name)
    elif isinstance(source, dict):
        config = fields(manifest["mcpServers"])
    else:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    servers = config.get("mcpServers", config)
    entries = fields(servers)
    if not isinstance(servers, dict) or any(
        not isinstance(server, dict) for server in entries.values()
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return list(entries)


def cached_servers(
    home: Path, marketplace: str, name: str, version: str | None
) -> list[str]:
    if (
        not version
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", version)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", marketplace)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name)
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    try:
        with ExitStack() as stack:
            root = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, root)
            for component in ("plugins", "cache", marketplace, name, version):
                root = _directory(stack, root, component)
            manifest = _document(
                _directory(stack, root, ".codex-plugin"), "plugin.json"
            )
            if manifest.get("name") != name:
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            return _servers(stack, root, manifest)
    except (OSError, FilesystemError):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS) from None
