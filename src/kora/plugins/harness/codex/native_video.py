import asyncio
import base64
import re
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from kora.ir.json import JsonObject
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.structured_output import same_descriptor
from kora.plugins.harness.codex.app_server_errors import ERROR_METHOD
from kora.plugins.harness.codex.app_server_rpc import (
    Notification,
    RpcError,
    RpcFailure,
    decode_object,
)
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.app_server_usage import USAGE_METHOD
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure, ChatGPTRefused
from kora.plugins.harness.codex.plugin_servers import SERVER_LIMIT
from kora.plugins.harness.codex.selected_startup import fields, single_entry
from kora.plugins.harness.video import MAX_FRAMES, Frame, VideoInput

PROVIDER = "video-understanding"
_SERVER = "codex_apps"
_CONNECTOR = "connector_openai_video_tool"
_METADATA = "video_understanding.get_metadata"
_VIEW = "video_understanding.video_view"
_MCP_STATUS = "mcpServer/startupStatus/updated"
_IDLE = {"type": "idle"}
_MIN_DURATION = 0.000001
_MAX_DURATION = 10_800
_COMMON_KEYWORDS = {"type", "title", "description", "default", "examples", "$schema"}
_VIEW_KEYWORDS = _COMMON_KEYWORDS | {
    "properties",
    "required",
    "additionalProperties",
    "dependentRequired",
    "minProperties",
    "maxProperties",
}
_NUMBER_BOUNDS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}
_SUFFIX = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
Call = Callable[[str, dict[str, object]], Awaitable[dict[str, object]]]


class VideoRefused(ChatGPTRefused):
    def __init__(self) -> None:
        super().__init__(ChatGPTFailure.TOOLS)


@contextmanager
def inspection_errors() -> Generator[None]:
    try:
        yield
    except TurnError as error:
        if error.reason is TurnFailure.STOP_BEFORE_START:
            raise
        raise VideoRefused() from None
    except RpcError as error:
        if error.reason in (
            RpcFailure.DEADLINE,
            RpcFailure.DECLINE_STOPPED,
            RpcFailure.DISCONNECTED,
            RpcFailure.TRUNCATED,
        ):
            raise
        raise VideoRefused() from None
    except (ChatGPTRefused, OSError, ValueError):
        raise VideoRefused() from None


def supports_video(provider: object, disabled: tuple[str, ...]) -> bool:
    return provider == PROVIDER and not {
        "plugins",
        "apps",
        "enable_mcp_apps",
    }.intersection(disabled)


def supports_video_file(path: Path) -> bool:
    return path.suffix.lower() in (".mp4", ".webm")


def require_profile(
    video: VideoInput,
    config: dict[str, object],
    origins: dict[str, object],
    disabled: tuple[str, ...],
    names: frozenset[str],
) -> None:
    apps = fields(config.get("apps"))
    features = fields(config.get("features"))
    defaults = fields(apps.get("_default"))
    connector = fields(apps.get(_CONNECTOR))
    tools = fields(connector.get("tools"))
    if (
        not supports_video(video.provider, disabled)
        or video.source is None
        or not supports_video_file(video.source)
        or _SERVER in names
        or any(features.get(key) is False for key in ("apps", "plugins"))
        or defaults.get("enabled") is False
        or connector.get("enabled") is False
        or connector.get("default_tools_enabled") is False
        or any(
            fields(tools.get(name)).get("enabled") is False
            or fields(tools.get(name)).get("approval_mode")
            not in (None, "auto", "writes")
            for name in (_METADATA, _VIEW)
        )
        or any(
            fields(setting).get("default_tools_approval_mode")
            not in (None, "auto", "writes")
            for setting in (
                defaults,
                connector,
                *fields(connector.get("links")).values(),
            )
        )
        or any(
            key.partition(".")[0] in ("apps", "plugins")
            and fields(fields(origin).get("name")).get("type")
            in ("project", "sessionFlags")
            for key, origin in origins.items()
        )
    ):
        raise VideoRefused()


def _has_turn(value: object, *, allow_root_thread: bool = False) -> bool:
    if isinstance(value, list):
        return any(_has_turn(entry) for entry in cast(list[object], value))
    if not isinstance(value, dict):
        return False
    data = cast("dict[str, object]", value)
    forbidden = (
        {"turnId", "turn", "item"}
        if allow_root_thread
        else {"turnId", "turn", "item", "thread"}
    )
    return (
        bool(data.keys() & forbidden)
        or data.get("turns", []) != []
        or any(_has_turn(entry) for entry in data.values())
    )


def _reject_turn(notice: Notification) -> None:
    if (
        notice.method.startswith(("turn/", "item/"))
        or notice.method in (ERROR_METHOD, USAGE_METHOD, "model/rerouted")
        or _has_turn(notice.params)
    ):
        raise VideoRefused()


def before_inspection(notice: Notification) -> None:
    _reject_turn(notice)
    if notice.method in (_MCP_STATUS, "thread/started", "thread/status/changed"):
        raise VideoRefused()


@dataclass(slots=True)
class VideoStartup:
    identity: Callable[[dict[str, object]], tuple[str, str]]
    thread: str | None = None
    model: str | None = None
    ready: bool = False

    def _bind(self, thread: object) -> None:
        if not isinstance(thread, str) or self.thread not in (None, thread):
            raise VideoRefused()
        self.thread = thread

    def bind_snapshot(self, response: dict[str, object]) -> None:
        thread = fields(response.get("thread"))
        thread_id, model = self.identity(thread)
        if (
            self.model not in (None, model)
            or thread.get("attachedToThreadId") is not None
            or thread.get("sessionId", thread_id) != thread_id
            or thread.get("preview", "") != ""
            or thread.get("status", _IDLE) != _IDLE
            or _has_turn(response, allow_root_thread=True)
        ):
            raise VideoRefused()
        self._bind(thread_id)
        self.model = model

    def observe(self, notice: Notification) -> None:
        params = fields(notice.params)
        if notice.method == "thread/started":
            if params.keys() != {"thread"}:
                raise VideoRefused()
            self.bind_snapshot(params)
            return
        _reject_turn(notice)
        if notice.method == "thread/status/changed":
            if params.keys() != {"threadId", "status"} or params.get("status") != _IDLE:
                raise VideoRefused()
            self._bind(params.get("threadId"))
            return
        if notice.method != _MCP_STATUS:
            return
        if (
            self.ready
            or params.get("name") != _SERVER
            or params.get("pluginId") is not None
            or params.get("environmentId") not in (None, "local")
            or params.get("status") not in ("starting", "ready")
        ):
            raise VideoRefused()
        self._bind(params.get("threadId"))
        self.ready = params.get("status") == "ready"


def _entries(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise VideoRefused()
    return [fields(item) for item in cast(list[object], value)]


async def _connectors(call: Call, thread: str | None = None) -> set[str]:
    params: dict[str, object] = {"forceRefresh": False}
    if thread is not None:
        params["threadId"] = thread
    apps = await call("app/installed", params)
    seen: set[str] = set()
    enabled: set[str] = set()
    for app in _entries(apps.get("apps")):
        key = app.get("id")
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key)
            or key in seen
            or not isinstance(app.get("enabled"), bool)
        ):
            raise VideoRefused()
        seen.add(key)
        if app["enabled"] is True:
            enabled.add(key)
            if key == _CONNECTOR and app.get("callable") is not True:
                raise VideoRefused()
    if _CONNECTOR not in enabled:
        raise VideoRefused()
    return enabled - {_CONNECTOR}


async def inspection_settings(call: Call) -> dict[str, object]:
    others = await _connectors(call)
    return {f"apps.{key}.enabled": False for key in sorted(others)}


def _input_schema(entry: object) -> dict[str, object]:
    tool = fields(entry)
    schema = fields(tool.get("inputSchema"))
    if (
        schema.get("type") != "object"
        or fields(tool.get("_meta")).get("openai/fileParams", []) != []
    ):
        raise VideoRefused()
    return schema


def _require_arguments(schema: dict[str, object], arguments: dict[str, object]) -> None:
    source: dict[str, object] = {
        "documents": [{"name": None, "schema": schema}],
        "constraints": [0],
        "metadata": {},
    }
    domain = SchemaDomain.PARAMETERS
    policy = {"profile": domain.value, "limits": domain_limits(domain)}
    if validate_standard_schema(arguments, source, domain, policy).outcome != "valid":
        raise VideoRefused()


def _view_arguments(reference: str, duration: float) -> dict[str, object]:
    return {
        "source_ref": reference,
        "start": 0,
        "end": duration,
        "fps": min(1.0, MAX_FRAMES / duration),
        "resolution": 512,
        "modalities": ["frames"],
    }


def _require_view_range(schema: dict[str, object]) -> None:
    if not schema.keys() <= _VIEW_KEYWORDS:
        raise VideoRefused()
    properties = fields(schema.get("properties"))
    for name in ("source_ref", "end", "fps"):
        rule = fields(properties.get(name, schema.get("additionalProperties")))
        bounds = {"minLength"} if name == "source_ref" else _NUMBER_BOUNDS
        if not rule.keys() <= _COMMON_KEYWORDS | bounds:
            raise VideoRefused()
    for duration in (_MIN_DURATION, _MAX_DURATION):
        _require_arguments(schema, _view_arguments("x", duration))


async def _registration(
    call: Call, thread: str, check_others: Callable[[dict[str, object]], object]
) -> tuple[dict[str, object], dict[str, object]]:
    if await _connectors(call, thread):
        raise VideoRefused()
    registration: dict[str, object] = {"threadId": thread, "server": _SERVER}
    listing: dict[str, object] = {
        "threadId": thread,
        "limit": SERVER_LIMIT,
        "detail": "toolsAndAuthOnly",
    }
    for _ in range(50):
        inventory = await call("mcpServerStatus/list", listing)
        rows = _entries(inventory.get("data"))
        apps = [row for row in rows if row.get("name") == _SERVER]
        if (
            len(rows) > SERVER_LIMIT
            or len(apps) != 1
            or inventory.get("nextCursor", False) is not None
        ):
            raise VideoRefused()
        server = apps[0]
        check_others(
            {"data": [row for row in rows if row is not server], "nextCursor": None}
        )
        if server.get("runtimeStatus") != "starting":
            break
        await asyncio.sleep(0.1)
    else:
        raise VideoRefused()
    if (
        server.get("runtimeStatus") != "connected"
        or server.get("environmentId") not in (None, "local")
        or server.get("pluginId") is not None
        or server.get("toolsError") is not None
        or server.get("authStatus") == "notLoggedIn"
    ):
        raise VideoRefused()
    if server.get("environmentId") is not None:
        registration["environmentId"] = server["environmentId"]
        listing["environmentId"] = server["environmentId"]
    tools = fields(server.get("tools"))
    if any(fields(entry).get("name") != name for name, entry in tools.items()):
        raise VideoRefused()
    selected = await call(
        "mcpServerStatus/list",
        {**listing, "serverName": _SERVER, "connectorId": _CONNECTOR},
    )
    row = single_entry(selected.get("data"))
    filtered = fields(row.get("tools"))
    if (
        selected.get("nextCursor", False) is not None
        or any(
            row.get(key) != server.get(key)
            for key in (
                "name",
                "environmentId",
                "pluginId",
                "runtimeStatus",
                "authStatus",
                "toolsError",
            )
        )
        or not {_METADATA, _VIEW} <= filtered.keys()
    ):
        raise VideoRefused()
    for name, entry in filtered.items():
        tool = fields(entry)
        meta = fields(tool.get("_meta"))
        ids = [meta[key] for key in ("connector_id", "connectorId") if key in meta]
        if (
            not same_descriptor(tools.get(name), cast("JsonObject", tool))
            or fields(tool.get("annotations")).get("readOnlyHint") is not True
            or not ids
            or any(key != _CONNECTOR for key in ids)
        ):
            raise VideoRefused()
    return registration, filtered


async def _invoke(
    call: Call, registration: dict[str, object], tool: str, arguments: dict[str, object]
) -> tuple[dict[str, object], list[dict[str, object]]]:
    result = await call(
        "mcpServer/tool/call", {**registration, "tool": tool, "arguments": arguments}
    )
    content = _entries(result.get("content"))
    if (
        (result.get("isError") is not None and result["isError"] is not False)
        or result.get("error") is not None
        or not content
        or content[0].get("type") != "text"
        or not isinstance(text := content[0].get("text"), str)
        or (header := decode_object(text.encode())) is None
    ):
        raise VideoRefused()
    return header, content[1:]


def _frames(
    header: dict[str, object], content: list[dict[str, object]], end: float
) -> tuple[Frame, ...]:
    count = header.get("frame_count")
    if (
        type(count) is not int
        or not 1 <= count <= MAX_FRAMES
        or len(content) != count * 2
        or header.get("audio_status") != "not_requested"
        or header.get("next_cursor") is not None
    ):
        raise VideoRefused()
    frames: list[Frame] = []
    for label, image in zip(content[::2], content[1::2], strict=True):
        if (
            label.get("type") != "text"
            or not isinstance(text := label.get("text"), str)
            or not (
                match := re.fullmatch(
                    r"Frame at ([0-9]{1,5})[.]([0-9]{1,9}) seconds[.]", text
                )
            )
            or image.get("type") != "image"
            or not isinstance(mime := image.get("mimeType"), str)
            or mime not in _SUFFIX
            or not isinstance(data := image.get("data"), str)
        ):
            raise VideoRefused()
        stamp = int(match[1]) * 1_000_000 + int(match[2].ljust(6, "0")[:6])
        if stamp >= end * 1_000_000:
            raise VideoRefused()
        frames.append(
            Frame(stamp, base64.b64decode(data, validate=True), _SUFFIX[mime])
        )
    return tuple(frames)


async def inspect_video(
    call: Call,
    thread: str,
    video: VideoInput,
    check_others: Callable[[dict[str, object]], object],
) -> tuple[Path, ...]:
    source = video.source
    if source is None or not source.is_absolute() or video.provider != PROVIDER:
        raise VideoRefused()
    with inspection_errors():
        registration, tools = await _registration(call, thread, check_others)
        metadata_schema = _input_schema(tools[_METADATA])
        view_schema = _input_schema(tools[_VIEW])
        path = fields(fields(metadata_schema.get("properties")).get("path"))
        if path.get("type") != "string":
            raise VideoRefused()
        arguments: dict[str, object] = {"path": str(source)}
        _require_arguments(metadata_schema, arguments)
        _require_view_range(view_schema)
        metadata, extra = await _invoke(call, registration, _METADATA, arguments)
        duration = metadata.get("duration_seconds")
        reference = metadata.get("source_ref")
        if (
            extra
            or not isinstance(reference, str)
            or not reference.strip()
            or not isinstance(duration, (int, float))
            or isinstance(duration, bool)
            or not _MIN_DURATION <= duration <= _MAX_DURATION
        ):
            raise VideoRefused()
        arguments = _view_arguments(reference, duration)
        _require_arguments(view_schema, arguments)
        header, content = await _invoke(call, registration, _VIEW, arguments)
        images = video.prepare(_frames(header, content, duration), source.parent)
        source.unlink()
        video.source = None
        return images
