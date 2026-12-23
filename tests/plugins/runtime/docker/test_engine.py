import asyncio
from pathlib import Path

import pytest

from kora.plugins.runtime.docker import (
    CandidateSpec,
    EngineClient,
    EngineError,
)
from kora.plugins.runtime.docker.archive import request_archive
from kora.plugins.runtime.docker.attach import AttachError, attach
from tests.plugins.runtime.docker.engine_peers import (
    CONTAINER,
    ENDPOINT,
    STAT,
    UPGRADE,
    engine_peer,
    frame,
    peer_socket,
)
from tests.plugins.runtime.docker.fake_engine import FakeEngineState, run_fake_engine
from tests.plugins.runtime.docker.test_archive import (
    ARCHIVE,
    END,
    ROOT,
    SECRET,
    USER,
    member,
)

DIGEST_IMAGE = "sha256:" + "a" * 64
DIGEST_REQUEST = "sha256:" + "b" * 64
IMAGE_REF = f"ghcr.io/realkarych/kora-worker@{DIGEST_IMAGE}"
NONCE = "0123456789abcdef0123456789abcdef"


def _spec() -> CandidateSpec:
    return CandidateSpec(
        image=IMAGE_REF,
        container_name="kora-cand-engine-test",
        volume_name="kora-work-engine-test",
        domain="domain-1",
        attempt="attempt-1",
        request_digest=DIGEST_REQUEST,
        nonce=NONCE,
        entrypoint=("/usr/local/bin/python3", "-I"),
        user="65534:65534",
        pids_limit=16,
        memory_bytes=64 * 1024 * 1024,
    )


def test_engine_lifecycle_round_trip_and_no_pull() -> None:
    spec = _spec()
    state = FakeEngineState(images={IMAGE_REF: {"Id": DIGEST_IMAGE}})

    with run_fake_engine(state) as server:
        client = EngineClient.from_path(server.socket_path, timeout_seconds=5.0)
        info = client.info()
        image = client.inspect_image(IMAGE_REF)
        missing_image = client.inspect_image(
            f"ghcr.io/realkarych/missing@{DIGEST_IMAGE}"
        )
        created_vol = client.create_volume(spec.volume_name, spec.labels)
        created = client.create_container(spec.container_name, spec.to_engine_payload())
        container_id = str(created["Id"])
        listed = client.list_containers_by_labels(spec.labels, include_stopped=True)
        client.start_container(container_id)
        running = client.inspect_container(container_id)
        client.stop_container(container_id, timeout_seconds=1)
        stopped = client.inspect_container(container_id)
        client.remove_container_and_volume(container_id, spec.volume_name)
        after_container = client.inspect_container(container_id)
        after_volume = client.inspect_volume(spec.volume_name)

    assert info["OSType"] == "linux"
    assert image == {"Id": DIGEST_IMAGE}
    assert missing_image is None
    assert created_vol["Name"] == spec.volume_name
    assert len(listed) == 1
    assert listed[0]["Id"] == container_id
    assert running is not None
    assert stopped is not None
    assert after_container is None
    assert after_volume is None
    assert not any(req.path.endswith("/images/create") for req in state.requests)
    delete_reqs = [req for req in state.requests if req.method == "DELETE"]
    assert delete_reqs[0].path == f"/v1.45/containers/{container_id}"
    assert delete_reqs[0].query == "force=1&v=1"


@pytest.mark.parametrize("running", [False, True])
def test_unstarted_cleanup_never_forces_a_racing_start_or_deletes_volumes(
    running: bool,
) -> None:
    spec = _spec()
    state = FakeEngineState(images={IMAGE_REF: {"Id": DIGEST_IMAGE}})
    with run_fake_engine(state) as server:
        client = EngineClient.from_path(server.socket_path)
        client.create_volume(spec.volume_name, spec.labels)
        created = client.create_container(spec.container_name, spec.to_engine_payload())
        container_id = str(created["Id"])
        if running:
            client.start_container(container_id)

        if running:
            with pytest.raises(EngineError, match="status=409"):
                client.remove_unstarted_container(container_id)
        else:
            client.remove_unstarted_container(container_id)

    assert (container_id in state.containers) == running
    assert spec.volume_name in state.volumes
    assert state.requests[-1].method == "DELETE"
    assert state.requests[-1].query == "force=0&v=0"


def test_engine_stop_accepts_304_already_stopped() -> None:
    spec = _spec()
    state = FakeEngineState(
        images={IMAGE_REF: {"Id": DIGEST_IMAGE}},
        stop_status=304,
    )

    with run_fake_engine(state) as server:
        client = EngineClient.from_path(server.socket_path)
        created = client.create_container(spec.container_name, spec.to_engine_payload())
        container_id = str(created["Id"])
        client.stop_container(container_id, timeout_seconds=2)

    assert any(req.path.endswith("/stop") for req in state.requests)


def test_engine_fails_when_container_or_volume_survives_delete() -> None:
    spec = _spec()
    container_state = FakeEngineState(
        images={IMAGE_REF: {"Id": DIGEST_IMAGE}},
        keep_container_on_delete=True,
    )
    volume_state = FakeEngineState(
        images={IMAGE_REF: {"Id": DIGEST_IMAGE}},
        keep_volume_on_delete=True,
    )

    with run_fake_engine(container_state) as server:
        client = EngineClient.from_path(server.socket_path)
        created = client.create_container(spec.container_name, spec.to_engine_payload())
        container_id = str(created["Id"])
        with pytest.raises(EngineError, match="resource_still_present"):
            client.remove_container_and_volume(container_id, spec.volume_name)

    with run_fake_engine(volume_state) as server:
        client = EngineClient.from_path(server.socket_path)
        created = client.create_container(spec.container_name, spec.to_engine_payload())
        container_id = str(created["Id"])
        with pytest.raises(EngineError, match="resource_still_present"):
            client.remove_container_and_volume(container_id, spec.volume_name)


def test_engine_enforces_bounded_reads_timeouts_and_redacts_body() -> None:
    oversized = FakeEngineState(override_raw_body=b'{"x":"' + b"a" * 2048 + b'"}')
    malformed = FakeEngineState(override_raw_body=b"{not-json")
    error_body = FakeEngineState(
        override_status=500,
        response_marker="SENSITIVE_DIAGNOSTIC_MARKER",
    )
    slow = FakeEngineState(delay_seconds=0.3)

    with run_fake_engine(oversized) as server:
        client = EngineClient.from_path(server.socket_path, max_response_bytes=512)
        with pytest.raises(EngineError, match="response_too_large"):
            client.info()

    with run_fake_engine(malformed) as server:
        client = EngineClient.from_path(server.socket_path)
        with pytest.raises(EngineError, match="invalid_response"):
            client.info()

    with run_fake_engine(error_body) as server:
        client = EngineClient.from_path(server.socket_path)
        with pytest.raises(EngineError, match="unexpected_status") as captured:
            client.info()
        assert "SENSITIVE_DIAGNOSTIC_MARKER" not in str(captured.value)

    with run_fake_engine(slow) as server:
        client = EngineClient.from_path(server.socket_path, timeout_seconds=0.05)
        with pytest.raises(EngineError, match="timeout"):
            client.info()


def test_engine_rejects_invalid_inputs_and_missing_socket(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sock"
    client = EngineClient.from_path(missing)

    with pytest.raises(EngineError, match="invalid_container_id"):
        client.start_container("../etc/passwd")
    with pytest.raises(EngineError, match="invalid_image_ref"):
        client.inspect_image("")
    with pytest.raises(EngineError, match="invalid_image_ref"):
        client.inspect_image(f"ghcr.io/../bad@{DIGEST_IMAGE}")
    with pytest.raises(EngineError, match="invalid_image_ref"):
        client.inspect_image("a" * 513)
    with pytest.raises(EngineError, match="transport_error") as captured:
        client.info()

    assert captured.value.__cause__ is None
    assert captured.value.__suppress_context__ is True
    assert str(missing) not in str(captured.value)


def test_engine_strips_raw_json_decode_cause_and_timeout_cause() -> None:
    malformed = FakeEngineState(override_raw_body=b"{SENSITIVE_BODY_SENTINEL_NOT_JSON")
    slow = FakeEngineState(delay_seconds=0.3)

    with run_fake_engine(malformed) as server:
        client = EngineClient.from_path(server.socket_path)
        with pytest.raises(EngineError, match="invalid_response") as bad_json:
            client.info()

    with run_fake_engine(slow) as server:
        client = EngineClient.from_path(server.socket_path, timeout_seconds=0.05)
        with pytest.raises(EngineError, match="timeout") as timed_out:
            client.info()

    assert bad_json.value.__cause__ is None
    assert bad_json.value.__suppress_context__ is True
    assert "SENSITIVE_BODY_SENTINEL_NOT_JSON" not in str(bad_json.value)
    assert timed_out.value.__cause__ is None
    assert timed_out.value.__suppress_context__ is True


def test_directory_archive_only_returns_the_four_exact_names() -> None:
    files = {
        "request.json": b"{}",
        "stdout": b"\xff\x00",
        "stderr": b"",
        "result.json": SECRET,
    }
    data = ROOT + b"".join(member("work/" + k, v) for k, v in files.items()) + END

    headers = (
        ("Content-Type", "application/x-tar"),
        ("Content-Length", str(len(data))),
    )
    with engine_peer(data, headers=headers) as (client, _):
        parsed = client.get_work_files(CONTAINER, USER)

    assert parsed == files


def test_put_targets_the_work_volume_on_the_full_container_id() -> None:
    with engine_peer(b"", headers=(("Content-Length", "0"),), directory=None) as (
        client,
        calls,
    ):
        client.put_request(CONTAINER, SECRET, USER)

    assert calls == [
        (
            "PUT",
            ENDPOINT + "&noOverwriteDirNonDir=1&copyUIDGID=1",
            "application/x-tar",
            request_archive(SECRET, USER),
        )
    ]


@pytest.mark.parametrize("chunked", [False, True])
def test_get_accepts_bounded_uncompressed_tar_over_the_private_socket(
    chunked: bool,
) -> None:
    if chunked:
        framing = ("Transfer-Encoding", "chunked")
        body = b"a00\r\n" + ARCHIVE + b"\r\n0\r\n\r\n"
    else:
        framing = ("Content-Length", str(len(ARCHIVE)))
        body = ARCHIVE
    headers = (("Content-Type", "application/x-tar"), framing)
    with engine_peer(body, headers=headers, limit=len(ARCHIVE)) as (client, calls):
        files = client.get_work_files(CONTAINER, USER)

    assert files == {"result.json": SECRET}
    assert calls == [("GET", ENDPOINT, "", b"")]


@pytest.mark.parametrize(
    "headers",
    [
        (),
        (("Content-Length", "9999"),),
        (("Content-Length", "2560"), ("Content-Length", "2560")),
        (("Content-Length", "2560"), ("Transfer-Encoding", "chunked")),
        (("Transfer-Encoding", "gzip"),),
        (("Content-Length", "2560"), ("Content-Encoding", "gzip")),
        (("Content-Length", "2560"), ("Content-Type", "application/json")),
    ],
)
def test_get_rejects_ambiguous_or_incomplete_http_responses(
    headers: tuple[tuple[str, str], ...],
) -> None:
    fields = (("Content-Type", "application/x-tar"), *headers)
    with engine_peer(ARCHIVE, headers=fields) as (client, _):
        with pytest.raises(EngineError) as error:
            client.get_work_files(CONTAINER, USER)

    assert SECRET.decode() not in str(error.value)


@pytest.mark.parametrize(
    "directory",
    [
        None,
        {**STAT, "linkTarget": "/other"},
        {**STAT, "name": "other"},
        {**STAT, "mode": 0o600},
    ],
)
def test_get_checks_workspace_path_metadata(
    directory: dict[str, object] | None,
) -> None:
    headers = (("Content-Type", "application/x-tar"), ("Content-Length", "2560"))
    with engine_peer(ARCHIVE, headers=headers, directory=directory) as (client, _):
        with pytest.raises(EngineError) as error:
            client.get_work_files(CONTAINER, USER)

    assert SECRET.decode() not in str(error.value)


@pytest.mark.parametrize("chunked", [False, True])
def test_archive_length_limit_includes_tar_headers_and_padding(chunked: bool) -> None:
    if chunked:
        body = b"a00\r\n" + ARCHIVE + b"\r\n0\r\n\r\n"
        framing = ("Transfer-Encoding", "chunked")
    else:
        body = ARCHIVE
        framing = ("Content-Length", str(len(body)))
    fields = (("Content-Type", "application/x-tar"), framing)

    with engine_peer(body, headers=fields, limit=len(ARCHIVE) - 1) as (client, _):
        with pytest.raises(EngineError) as error:
            client.get_work_files(CONTAINER, USER)

    assert error.value.code == "response_too_large"


def test_refuse_missing_chunk_terminator_even_after_complete_tar() -> None:
    body = b"a00\r\n" + ARCHIVE + b"\r\n"
    fields = (("Content-Type", "application/x-tar"), ("Transfer-Encoding", "chunked"))

    with engine_peer(body, headers=fields) as (client, _):
        with pytest.raises(EngineError) as error:
            client.get_work_files(CONTAINER, USER)

    assert error.value.code == "transport_error"


@pytest.mark.parametrize("status", [200, 302, 404, 500])
def test_put_rejects_unexpected_reply_without_disclosing_payload(status: int) -> None:
    headers = (("Content-Length", str(len(SECRET))),)

    with engine_peer(SECRET, headers=headers, status=status) as (client, _):
        with pytest.raises(EngineError) as error:
            client.put_request(CONTAINER, SECRET, USER)

    assert SECRET.decode() not in str(error.value)


def test_insufficient_readback_budget_refuses_before_connecting(tmp_path: Path) -> None:
    client = EngineClient.from_path(tmp_path / "missing", max_response_bytes=4095)

    with pytest.raises(EngineError) as error:
        client.put_request(CONTAINER, SECRET, USER)

    assert error.value.code == "response_too_large"


def test_inspection_does_not_discard_duplicate_identity_fields() -> None:
    body = b'{"State":{"Running":true,"Running":false}}'
    headers = (("Content-Length", str(len(body))),)

    with engine_peer(body, headers=headers, directory=None) as (client, _):
        with pytest.raises(EngineError) as error:
            client.inspect_container(CONTAINER)

    assert error.value.code == "invalid_response"


@pytest.mark.asyncio
async def test_half_close_drains_separate_bounded_output_streams() -> None:
    received: list[bytes] = []

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(UPGRADE + frame(1, b"ready"))
        await writer.drain()
        received.append(await reader.read())
        writer.write(frame(2, b"diagnostic") + frame(1, b"result"))
        await writer.drain()

    deadline = asyncio.get_running_loop().time() + 5

    async with (
        peer_socket(peer) as path,
        attach(path, CONTAINER, deadline=deadline) as streams,
    ):
        greeting = await streams.stdout.readexactly(5)
        streams.stdin.write(b"request")
        await streams.stdin.drain()
        streams.stdin.write_eof()
        result = await streams.stdout.read()

    assert received == [b"request"]
    assert greeting == b"ready"
    assert result == b"result"
    assert streams.stderr == b"diagnostic"
    assert streams.stdout.input_closed
    assert streams.stdin.is_closing()
    assert "diagnostic" not in repr(streams)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 200 OK\r\n\r\n",
        UPGRADE.replace(b"multiplexed", b"raw"),
        UPGRADE.replace(b"tcp", b"websocket"),
        UPGRADE.replace(b"Upgrade: tcp", b"Upgrade: tcp\r\nUpgrade: tcp"),
        UPGRADE.replace(b"Upgrade: tcp", b"Content-Length: 0\r\nUpgrade: tcp"),
        b"HTTP/1.1 101 UPGRADED\r\nX: " + b"a" * 8193,
        UPGRADE + b"\x01",
        UPGRADE + frame(2, b"message")[:-1],
        UPGRADE + frame(3, b"error"),
        UPGRADE + frame(0, b"stdin"),
        UPGRADE + b"\x01\x01\x00\x00\x00\x00\x00\x01a",
        UPGRADE + frame(1, b""),
        UPGRADE + b"\x01\x00\x00\x00\xff\xff\xff\xff",
        UPGRADE + b"\x02\x00\x00\x00\x00\x10\x00\x01",
    ],
    ids=[
        "downgrade",
        "tty",
        "wrong-upgrade",
        "duplicate",
        "framing",
        "overlong",
        "short-header",
        "short-data",
        "engine-error",
        "stdin",
        "reserved",
        "empty",
        "oversize",
        "large-stderr",
    ],
)
async def test_attach_refuses_invalid_peer_without_leaking_data(
    response: bytes,
) -> None:
    async def peer(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(response)
        await writer.drain()

    deadline = asyncio.get_running_loop().time() + 5

    async with peer_socket(peer) as path:
        with pytest.raises(AttachError) as refused:
            async with attach(path, CONTAINER, deadline=deadline) as streams:
                await streams.stdout.read()

    assert str(refused.value) == "Docker attach stream refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("handshake", [True, False])
async def test_cancellation_closes_socket_and_joins_reader(handshake: bool) -> None:
    ready = asyncio.Event()
    closed = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 5

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if handshake:
            ready.set()
        else:
            writer.write(UPGRADE)
            await writer.drain()
        if not await reader.read():
            closed.set()

    async def consume(path: str) -> None:
        async with attach(path, CONTAINER, deadline=deadline) as streams:
            ready.set()
            await streams.stdout.read()

    async with peer_socket(peer) as path:
        task = asyncio.create_task(consume(path))
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert closed.is_set()


@pytest.mark.parametrize(
    "body",
    [
        b'[{"Id":"first","Id":"second"}]',
        b'[{"Labels":{"private":NaN}}]',
        b'[{"Labels":{"private":Infinity}}]',
        b'[{"private":1e999}]',
        b'[{"private":' + b"[" * 4096 + b"]" * 4096 + b"}]",
    ],
    ids=["duplicate", "nan", "infinity", "overflow", "depth"],
)
def test_container_discovery_refuses_ambiguous_engine_json(body: bytes) -> None:
    headers = (("Content-Length", str(len(body))),)

    with engine_peer(body, headers=headers, directory=None) as (client, _):
        with pytest.raises(EngineError) as error:
            client.list_containers_by_labels({"attempt": "a"})

    assert error.value.code == "invalid_response"
    assert error.value.endpoint == "containers/json"
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ is True
    assert "private" not in str(error.value)
