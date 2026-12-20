from pathlib import Path

import pytest

from kora.plugins.runtime.docker import (
    CandidateSpec,
    EngineClient,
    EngineError,
)
from tests.plugins.runtime.docker.fake_engine import FakeEngineState, run_fake_engine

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
