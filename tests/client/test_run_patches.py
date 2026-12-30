import asyncio
import errno
import json
import stat
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest
from mcp import types
from mcp.server import ServerRequestContext
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from kora.cli.patches import download_patch, format_patches
from kora.client import ApiError, ClientError, Failure, KoraClient
from kora.conformance.capture import Capture
from kora.ir.json import JsonObject
from kora.mcp.operating import OperatingTools
from kora.models.run_patches import MAX_PATCH_BYTES, PATCH_CHUNK_BYTES, PATCH_PAGE_BYTES
from tests.api.support import api_capture
from tests.cli.process import kora
from tests.client.support import CREDENTIAL

__all__ = ["api_capture"]

ORIGIN = "http://127.0.0.1"
RUN = "run_" + "1" * 26
ATTEMPT = "att_" + "2" * 26
OTHER = "att_" + "3" * 26
TARGET: JsonObject = {"namespace": "team", "run_id": RUN}
PATH = f"/api/v1/namespaces/team/runs/{RUN}/patches"
PAGE = PATCH_CHUNK_BYTES
DATA = b"private patch\x00\xff" + b"x" * PAGE
EMPTY: JsonObject = {**TARGET, "items": [], "chunk": None}


def summary(data: bytes = DATA) -> JsonObject:
    return {
        "attempt_id": ATTEMPT,
        "node_path": "loop@2.check",
        "base_rev": "a" * 40,
        "size_bytes": len(data),
        "sha256": sha256(data).hexdigest(),
        "empty": not data,
        "availability": "available",
    }


def page(offset: int = 0, data: bytes = DATA, **changes: str) -> JsonObject:
    end = offset + PAGE
    return {
        **TARGET,
        "items": [{**summary(data), **changes}],
        "chunk": {
            "offset": offset,
            "data_base64": b64encode(data[offset:end]).decode("ascii"),
            "next_offset": end if end < len(data) else None,
        },
    }


class PatchApi:
    def __init__(self, *pages: JsonObject, status: int = 200) -> None:
        self.pages = iter(pages)
        self.status = status
        self.requests: list[tuple[str, str, bytes]] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.requests.append((scope["method"], scope["path"], scope["query_string"]))
        response = JSONResponse(next(self.pages), self.status)
        await response(scope, receive, send)


def query(offset: int) -> bytes:
    return f"attempt_id={ATTEMPT}&offset={offset}".encode()


@pytest.mark.asyncio
async def test_sdk_metadata_does_not_download_patches() -> None:
    items = [
        {**summary(), "attempt_id": "att_" + str(i) * 26, "availability": state}
        for i, state in enumerate(("worker_only", "expired", "restricted", "available"))
    ]
    document: JsonObject = {**EMPTY, "items": [*items]}
    api = PatchApi(EMPTY, document)

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        empty = await client.list_run_patches("team", RUN)
        listed = await client.list_run_patches("team", RUN)

    assert empty.response.items == ()
    assert format_patches(empty) == "No patches."
    assert "restricted" in format_patches(listed)
    assert listed.document == document
    assert listed.response.chunk is None
    assert api.requests == [("GET", PATH, b"")] * 2


@pytest.mark.asyncio
async def test_cli_lists_size_change_marker_and_full_digest_for_each_patch() -> None:
    api = PatchApi(
        {**EMPTY, "items": [summary(b""), {**summary(), "attempt_id": OTHER}]}
    )

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        listed = await client.list_run_patches("team", RUN)
        empty, changed = format_patches(listed).splitlines()

    assert empty.endswith(f"0 bytes  No changes  sha256={sha256(b'').hexdigest()}")
    assert changed.endswith(
        f"{len(DATA)} bytes  Changes  sha256={sha256(DATA).hexdigest()}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempt", "offset"),
    [
        (None, 0),
        (ATTEMPT, None),
        ("private", 0),
        (ATTEMPT, False),
        (ATTEMPT, 1),
        (ATTEMPT, -PAGE),
        (ATTEMPT, MAX_PATCH_BYTES),
    ],
)
async def test_sdk_rejects_invalid_selectors_before_sending(
    attempt: str | None, offset: int | None
) -> None:
    api = PatchApi()

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        with pytest.raises(ApiError) as failure:
            await client.list_run_patches(
                "team", RUN, attempt_id=attempt, offset=offset
            )

    assert api.requests == []
    assert failure.value.code == "API003"
    assert "private" not in str(failure.value.body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "response"),
    [
        ("namespace", {**page(), "namespace": "other"}),
        ("run", {**page(), "run_id": "run_" + "2" * 26}),
        ("attempt", page(attempt_id=OTHER)),
        ("offset", page(PAGE)),
        ("absent", EMPTY),
        ("unsolicited", page()),
        (
            "encoding",
            {
                **page(),
                "chunk": {"offset": 0, "data_base64": "private!", "next_offset": PAGE},
            },
        ),
        ("excess", {**EMPTY, "extra": "x" * PATCH_PAGE_BYTES}),
    ],
)
async def test_sdk_rejects_mismatched_patch_pages(
    label: str, response: JsonObject
) -> None:
    api = PatchApi(response)
    attempt, offset = (None, None) if label == "unsolicited" else (ATTEMPT, 0)

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        with pytest.raises(ClientError) as failure:
            await client.list_run_patches(
                "team", RUN, attempt_id=attempt, offset=offset
            )

    expected = Failure.RESPONSE_LIMIT if label == "excess" else Failure.SCHEMA
    assert failure.value.reason == expected
    assert "private" not in str(failure.value.envelope())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data", [b"", b"one", DATA, bytes(2 * PAGE)], ids=["empty", "short", "two", "full"]
)
async def test_cli_saves_verified_bytes_privately(tmp_path: Path, data: bytes) -> None:
    output = tmp_path / "private-name.patch"
    offsets = range(0, max(1, len(data)), PAGE)
    api = PatchApi(*(page(offset, data) for offset in offsets))
    marker = "Changes" if data else "No changes"

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        result = await download_patch(client, "team", RUN, ATTEMPT, output)
        receipt = format_patches(result)

    assert result.model_dump(mode="json") == summary(data)
    assert receipt == (
        f"Saved {len(data)} bytes  {marker}  sha256={sha256(data).hexdigest()}"
    )
    assert "private" not in receipt
    assert output.read_bytes() == data
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [output]
    assert api.requests == [("GET", PATH, query(offset)) for offset in offsets]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["digest", "base", "replay", "attempt"])
async def test_cli_refuses_inconsistent_download_before_creating_file(
    tmp_path: Path, change: str
) -> None:
    first = page()
    last = page(PAGE)
    if change == "digest":
        first = page(sha256="b" * 64)
        last = page(PAGE, sha256="b" * 64)
    elif change == "base":
        last = page(PAGE, base_rev="b" * 40)
    elif change == "replay":
        last = first
    else:
        last = page(PAGE, attempt_id=OTHER)
    api = PatchApi(first, last)
    output = tmp_path / "private.patch"

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        with pytest.raises(ClientError) as failure:
            await download_patch(client, "team", RUN, ATTEMPT, output)

    assert failure.value.reason == Failure.SCHEMA
    assert "private" not in str(failure.value.envelope())
    assert list(tmp_path.iterdir()) == []
    assert api.requests == [("GET", PATH, query(0)), ("GET", PATH, query(PAGE))]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "symlink", "parent"])
async def test_cli_refuses_existing_paths_without_downloading(
    kind: str, tmp_path: Path
) -> None:
    output = tmp_path / "private.patch"
    if kind == "file":
        output.write_bytes(b"original")
    elif kind == "symlink":
        output.symlink_to(tmp_path / "absent")
    else:
        output.symlink_to(tmp_path, target_is_directory=True)
        output = output / "absent"
    api = PatchApi()

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        with pytest.raises(
            OSError,
            check=lambda exc: (
                isinstance(exc, FileExistsError)
                or exc.errno in (errno.ENOTDIR, errno.ELOOP)
            ),
        ):
            await download_patch(client, "team", RUN, ATTEMPT, output)

    assert api.requests == []
    assert not (tmp_path / "absent").exists()
    if kind == "file":
        assert output.read_bytes() == b"original"
    else:
        assert (tmp_path / "private.patch").is_symlink()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_cli_does_not_publish_a_cancelled_or_conflicting_download(
    tmp_path: Path, cancel: bool
) -> None:
    ready = asyncio.Event()
    resume = asyncio.Event()
    output = tmp_path / "private.patch"
    api = PatchApi(page(), page(PAGE))

    async def hold(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["query_string"] == query(PAGE):
            ready.set()
            await resume.wait()
        await api(scope, receive, send)

    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=hold) as client:
        task = asyncio.create_task(download_patch(client, "team", RUN, ATTEMPT, output))
        async with asyncio.timeout(5):
            await ready.wait()
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                output.write_bytes(b"original")
                resume.set()
                with pytest.raises(FileExistsError):
                    await task

    if cancel:
        assert list(tmp_path.iterdir()) == []
    else:
        assert list(tmp_path.iterdir()) == [output]
        assert output.read_bytes() == b"original"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flags",
    [
        ["--attempt", ATTEMPT],
        ["--offset", "0"],
        ["--output", "private"],
        ["--attempt", ATTEMPT, "--offset", "0", "--output", "private"],
        ["--attempt", ATTEMPT, "--offset", "private"],
        ["--attempt", "private", "--output", "private"],
    ],
)
async def test_cli_requires_explicit_valid_patch_selection(flags: list[str]) -> None:
    args = ["patches", RUN, "--namespace", "team", "--json", *flags]

    result = await kora(args, {})

    assert result.code == 2
    assert result.stderr == b""
    assert json.loads(result.stdout)["error"]["code"] == "API003"
    assert b"private" not in result.stdout


@pytest.mark.asyncio
async def test_cli_reports_an_existing_output_without_disclosing_its_path(
    tmp_path: Path,
) -> None:
    output = tmp_path / "private.patch"
    output.write_bytes(b"original")
    args = ["patches", RUN, "--attempt", ATTEMPT, "--output", str(output), "--json"]
    environment = {
        "KORA_URL": ORIGIN,
        "KORA_NAMESPACE": "team",
        "KORA_TOKEN": CREDENTIAL,
    }

    result = await kora(args, environment)

    assert result.code == 1
    assert result.stderr == b""
    assert b"private" not in result.stdout
    assert "already exists" in json.loads(result.stdout)["error"]["message"]
    assert output.read_bytes() == b"original"


@pytest.mark.asyncio
async def test_cli_never_prints_a_patch_page_without_json() -> None:
    args = ["patches", RUN, "--attempt", ATTEMPT, "--offset", "0"]

    result = await kora(args, {})

    assert result.code == 2
    assert result.stdout == b""
    assert b"--json" in result.stderr


def context() -> ServerRequestContext[object]:
    return cast("ServerRequestContext[object]", object())


async def call(tools: OperatingTools, **options: object) -> types.CallToolResult:
    return await tools.call_tool(
        context(),
        types.CallToolRequestParams(
            name="kora_patches", arguments={**TARGET, **options}
        ),
    )


@pytest.mark.asyncio
async def test_operating_tool_returns_only_explicit_pages(api_capture: Capture) -> None:
    metadata: JsonObject = {**EMPTY, "items": [summary()]}
    content = page()
    api = PatchApi(metadata, content, content)
    async with KoraClient(
        ORIGIN, CREDENTIAL, asgi_app=api, diagnostics=api_capture.diagnostics
    ) as client:
        tools = OperatingTools(client, api_capture.diagnostics)

        listing = await tools.list_tools(context(), None)
        listed = await call(tools)
        downloaded = await call(tools, attempt_id=ATTEMPT, offset=0)
        sdk = await client.list_run_patches("team", RUN, attempt_id=ATTEMPT, offset=0)
    diagnostics = api_capture.finish()

    (tool,) = (tool for tool in listing.tools if tool.name == "kora_patches")
    assert tool.input_schema["additionalProperties"] is False
    assert set(tool.input_schema["properties"]) == {
        "namespace",
        "run_id",
        "attempt_id",
        "offset",
    }
    assert "untrusted" in str(tool.description)
    assert not listed.is_error
    assert listed.structured_content == metadata
    assert not downloaded.is_error
    assert downloaded.structured_content == sdk.document == content
    assert isinstance(downloaded.content[0], types.TextContent)
    assert json.loads(downloaded.content[0].text) == content
    assert api.requests == [
        ("GET", PATH, b""),
        ("GET", PATH, query(0)),
        ("GET", PATH, query(0)),
    ]
    assert b64encode(DATA[:12]).decode() not in str(diagnostics) + repr(sdk)


@pytest.mark.asyncio
async def test_operating_tool_refuses_paths_and_invalid_patch_queries(
    api_capture: Capture,
) -> None:
    api = PatchApi()
    queries: list[dict[str, object]] = [
        {"output": "/private", "attempt_id": ATTEMPT, "offset": 0},
        {"namespace": "../private"},
        {"run_id": "private"},
        {"attempt_id": ATTEMPT},
        {"offset": 0},
        {"attempt_id": "private", "offset": 0},
        {"attempt_id": ATTEMPT, "offset": "0"},
        {"attempt_id": ATTEMPT, "offset": False},
        {"attempt_id": ATTEMPT, "offset": 8},
    ]
    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        tools = OperatingTools(client, api_capture.diagnostics)

        results = [await call(tools, **options) for options in queries]

    assert api.requests == []
    assert "private" not in str(results)
    for result in results:
        assert result.is_error
        assert result.structured_content is not None
        assert result.structured_content["error"]["code"] == "API003"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "code"), [(403, "API005"), (404, "API001")])
async def test_patch_access_errors_preserved_without_saving(
    api_capture: Capture, tmp_path: Path, status: int, code: str
) -> None:
    document: JsonObject = {
        "error": {
            "code": code,
            "message": "Access denied." if status == 403 else "No such patch.",
            "location": None,
            "retryable": False,
            "request_id": "req_patch",
            "details": {},
        }
    }
    api = PatchApi(document, document, status=status)
    output = tmp_path / "private.patch"
    async with KoraClient(ORIGIN, CREDENTIAL, asgi_app=api) as client:
        tools = OperatingTools(client, api_capture.diagnostics)

        with pytest.raises(ApiError) as refusal:
            await download_patch(client, "team", RUN, ATTEMPT, output)
        result = await call(tools, attempt_id=ATTEMPT, offset=0)

    assert result.is_error
    assert refusal.value.status == status
    assert result.structured_content == refusal.value.body == document
    assert list(tmp_path.iterdir()) == []
    assert api.requests == [("GET", PATH, query(0))] * 2
