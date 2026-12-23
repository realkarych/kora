import os
from pathlib import Path
from typing import cast

import pytest

from kora.conformance.capture import Capture
from kora.plugins.runtime.docker import (
    BindingKey,
    BindingRegistry,
    BindingState,
    CandidateSpec,
    CleanupRefusedError,
    EngineClient,
    VerificationError,
    cgroup_paths,
    cgroup_v2_absent,
    cleanup_verified_container,
    resolve_ambiguous_create,
    verify_termination,
)
from kora.plugins.runtime.docker.spec import JsonObject
from kora.protocols.errors import KoraProtocolError
from tests.plugins.runtime.docker.fake_engine import FakeEngineState, run_fake_engine
from tests.plugins.runtime.docker.memory_engine import InMemoryDockerEngine
from tests.plugins.runtime.docker.test_transfer import DIGEST, candidate, diagnostics

__all__ = ["diagnostics"]

DIGEST_IMAGE = "sha256:" + "a" * 64
DIGEST_REQUEST = "sha256:" + "b" * 64
CONTAINER_ID = "c" * 64
OTHER_CONTAINER_ID = "d" * 64
NONCE = "0123456789abcdef0123456789abcdef"


def _setup_binding(
    tmp_path: Path,
) -> tuple[BindingRegistry, BindingKey, CandidateSpec]:
    key = BindingKey(
        attempt_id="attempt-1",
        execution_domain_id="domain-1",
        worker_id="worker-1",
        incarnation_id="inc-1",
        lease_epoch=1,
        dispatcher_id="dispatcher-1",
        request_digest=DIGEST_REQUEST,
    )
    spec = CandidateSpec(
        image=f"ghcr.io/realkarych/kora-worker@{DIGEST_IMAGE}",
        container_name=key.container_name(),
        volume_name=key.volume_name(),
        domain=key.execution_domain_id,
        attempt=key.attempt_id,
        request_digest=key.request_digest,
        nonce=NONCE,
        entrypoint=("/usr/local/bin/python3", "-I"),
        user="65534:65534",
        pids_limit=16,
        memory_bytes=64 * 1024 * 1024,
    )
    registry = BindingRegistry(tmp_path / "bindings")
    registry.reserve(
        key,
        image_digest=spec.image_digest,
        volume_id=spec.volume_name,
        labels_digest=spec.labels_digest,
        nonce=spec.nonce,
        role=spec.role,
    )
    return registry, key, spec


def _make_inspected(
    spec: CandidateSpec,
    *,
    container_id: str = CONTAINER_ID,
    image_id: str = DIGEST_IMAGE,
    status: str = "exited",
    pid: int = 0,
    started_at: str = "2026-12-19T21:00:00Z",
    finished_at: str = "2026-12-19T21:00:05Z",
    exit_code: int = 137,
    oom_killed: bool = False,
    restart_count: int = 0,
) -> JsonObject:
    state = FakeEngineState()
    return state.add_container_record(
        container_id,
        spec.container_name,
        spec.to_engine_payload(),
        image_id=image_id,
        status=status,
        pid=pid,
        started_at=started_at,
        finished_at=finished_at,
        exit_code=exit_code,
        oom_killed=oom_killed,
        restart_count=restart_count,
    )


def test_resolve_ambiguous_create_matches_and_fails_closed(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    record = registry.get(key)
    assert record is not None
    empty_state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    matching_state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    matching_state.add_container_record(
        CONTAINER_ID,
        spec.container_name,
        spec.to_engine_payload(),
        image_id=DIGEST_IMAGE,
    )
    drifted_state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    drifted_payload = spec.to_engine_payload()
    cast(JsonObject, drifted_payload["HostConfig"])["NetworkMode"] = "bridge"
    drifted_state.add_container_record(
        CONTAINER_ID,
        spec.container_name,
        drifted_payload,
        image_id=DIGEST_IMAGE,
    )
    duplicate_state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    duplicate_state.add_container_record(
        CONTAINER_ID,
        spec.container_name,
        spec.to_engine_payload(),
        image_id=DIGEST_IMAGE,
    )
    duplicate_state.add_container_record(
        OTHER_CONTAINER_ID,
        f"{spec.container_name}-dup",
        spec.to_engine_payload(),
        image_id=DIGEST_IMAGE,
    )

    with run_fake_engine(empty_state) as server:
        missing = resolve_ambiguous_create(
            EngineClient.from_path(server.socket_path), record, spec.labels
        )
    with run_fake_engine(matching_state) as server:
        resolved = resolve_ambiguous_create(
            EngineClient.from_path(server.socket_path), record, spec.labels
        )
    with run_fake_engine(drifted_state) as server:
        with pytest.raises(VerificationError, match="unsafe_network_mode"):
            resolve_ambiguous_create(
                EngineClient.from_path(server.socket_path), record, spec.labels
            )
    with run_fake_engine(duplicate_state) as server:
        with pytest.raises(VerificationError, match="multiple_matching_containers"):
            resolve_ambiguous_create(
                EngineClient.from_path(server.socket_path), record, spec.labels
            )

    assert missing is None
    assert resolved == CONTAINER_ID


def test_resolve_ambiguous_create_rejects_docker_socket_mount(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    record = registry.get(key)
    assert record is not None
    state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    payload = spec.to_engine_payload()
    cast(JsonObject, payload["HostConfig"])["Mounts"] = [
        {
            "Type": "bind",
            "Source": "/var/run/docker.sock",
            "Target": "/var/run/docker.sock",
            "ReadOnly": False,
        }
    ]
    state.add_container_record(
        CONTAINER_ID, spec.container_name, payload, image_id=DIGEST_IMAGE
    )

    with run_fake_engine(state) as server:
        with pytest.raises(VerificationError, match="forbidden_mount_path"):
            resolve_ambiguous_create(
                EngineClient.from_path(server.socket_path), record, spec.labels
            )


def test_verify_termination_records_oom_killed_true_and_false(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    normal_exit = _make_inspected(spec, oom_killed=False)
    oom_exit = _make_inspected(spec, oom_killed=True, exit_code=137)

    normal_evidence = verify_termination(
        normal_exit,
        record,
        spec.labels,
        cgroup_root=cgroup_root,
        verified_at="2026-12-19T21:00:06Z",
    )
    oom_evidence = verify_termination(
        oom_exit,
        record,
        spec.labels,
        cgroup_root=cgroup_root,
        verified_at="2026-12-19T21:00:06Z",
    )

    assert normal_evidence.oom_killed is False
    assert normal_evidence.cgroup_absent is True
    assert oom_evidence.oom_killed is True
    assert oom_evidence.exit_code == 137


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("id", "container_id_mismatch"),
        ("name", "container_name_mismatch"),
        ("image", "image_digest_mismatch"),
        ("floating_config_image", "floating_image_ref"),
        ("labels", "labels_mismatch"),
        ("restart_count", "container_restarted"),
        ("started_at", "started_at_changed"),
        ("status", "container_not_exited"),
        ("pid", "container_pid_active"),
        ("exit_code", "invalid_exit_code"),
        ("oom_killed", "invalid_oom_killed"),
    ],
)
def test_verify_termination_rejects_all_invalid_states(
    tmp_path: Path, mutation: str, expected_code: str
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    inspected = _make_inspected(spec)
    state = cast(JsonObject, inspected["State"])
    config = cast(JsonObject, inspected["Config"])
    if mutation == "id":
        inspected["Id"] = OTHER_CONTAINER_ID
    elif mutation == "name":
        inspected["Name"] = "/other-name"
    elif mutation == "image":
        inspected["Image"] = "sha256:" + "9" * 64
    elif mutation == "floating_config_image":
        config["Image"] = "python:3.11"
    elif mutation == "labels":
        cast(dict[str, str], config["Labels"])["kora.worker.domain"] = "domain-2"
    elif mutation == "restart_count":
        inspected["RestartCount"] = 1
    elif mutation == "started_at":
        state["StartedAt"] = "2026-12-19T22:00:00Z"
    elif mutation == "status":
        state["Status"] = "running"
    elif mutation == "pid":
        state["Pid"] = 42
    elif mutation == "exit_code":
        state["ExitCode"] = False
    elif mutation == "oom_killed":
        state["OOMKilled"] = "false"

    with pytest.raises(VerificationError, match=expected_code):
        verify_termination(inspected, record, spec.labels, cgroup_root=cgroup_root)


def test_cgroup_lookup_error_is_not_absence(tmp_path: Path) -> None:
    (tmp_path / "docker").write_text("not a directory")

    absent = cgroup_v2_absent(CONTAINER_ID, tmp_path)

    assert absent is False


def test_verify_termination_rejects_present_cgroup_v2_paths(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    inspected = _make_inspected(spec)
    docker_root = tmp_path / "cg-docker"
    systemd_root = tmp_path / "cg-systemd"
    symlink_root = tmp_path / "cg-symlink"
    docker_dir, _ = cgroup_paths(CONTAINER_ID, docker_root)
    docker_dir.mkdir(parents=True)
    _, scope_dir = cgroup_paths(CONTAINER_ID, systemd_root)
    scope_dir.mkdir(parents=True)
    symlink_dir, _ = cgroup_paths(CONTAINER_ID, symlink_root)
    symlink_dir.parent.mkdir(parents=True)
    os.symlink(tmp_path / "missing-target", symlink_dir)

    with pytest.raises(VerificationError, match="cgroup_still_present"):
        verify_termination(inspected, record, spec.labels, cgroup_root=docker_root)
    with pytest.raises(VerificationError, match="cgroup_still_present"):
        verify_termination(inspected, record, spec.labels, cgroup_root=systemd_root)
    with pytest.raises(VerificationError, match="cgroup_still_present"):
        verify_termination(inspected, record, spec.labels, cgroup_root=symlink_root)


def test_cleanup_runs_only_after_durable_termination_evidence(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    engine_state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    engine_state.add_container_record(
        CONTAINER_ID,
        spec.container_name,
        spec.to_engine_payload(),
        image_id=DIGEST_IMAGE,
        status="exited",
        pid=0,
        started_at="2026-12-19T21:00:00Z",
        finished_at="2026-12-19T21:00:05Z",
        exit_code=137,
        oom_killed=True,
    )
    engine_state.volumes[spec.volume_name] = {
        "Name": spec.volume_name,
        "Driver": "local",
    }
    registry.record_created(key, container_id=CONTAINER_ID)
    running = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )

    with run_fake_engine(engine_state) as server:
        client = EngineClient.from_path(server.socket_path)
        with pytest.raises(CleanupRefusedError, match="termination_not_recorded"):
            cleanup_verified_container(client, registry, key)
        assert not any(req.method == "DELETE" for req in engine_state.requests)

        inspected = client.inspect_container(CONTAINER_ID)
        assert inspected is not None
        evidence = verify_termination(
            inspected,
            running,
            spec.labels,
            cgroup_root=cgroup_root,
            verified_at="2026-12-19T21:00:06Z",
        )
        registry.record_terminated(key, evidence)
        cleaned = cleanup_verified_container(client, registry, key)
        retried = cleanup_verified_container(client, registry, key)

    assert cleaned.state == BindingState.CLEANED
    assert cleaned.termination is not None
    assert cleaned.termination.oom_killed is True
    assert retried == cleaned
    assert CONTAINER_ID not in engine_state.containers
    assert spec.volume_name not in engine_state.volumes
    assert any(req.method == "DELETE" for req in engine_state.requests)


@pytest.mark.parametrize(
    "ipc_mode",
    ["host", "shareable", "", "container:other"],
)
def test_resolve_ambiguous_create_rejects_unsafe_ipc_mode(
    tmp_path: Path, ipc_mode: str
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    record = registry.get(key)
    assert record is not None
    state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    payload = spec.to_engine_payload()
    cast(JsonObject, payload["HostConfig"])["IpcMode"] = ipc_mode
    state.add_container_record(
        CONTAINER_ID, spec.container_name, payload, image_id=DIGEST_IMAGE
    )

    with run_fake_engine(state) as server:
        with pytest.raises(VerificationError, match="unsafe_ipc_mode"):
            resolve_ambiguous_create(
                EngineClient.from_path(server.socket_path), record, spec.labels
            )


def test_resolve_ambiguous_create_rejects_bad_labels_and_drifted_id(
    tmp_path: Path,
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    reserved = registry.get(key)
    assert reserved is not None
    created = registry.record_created(key, container_id=CONTAINER_ID)
    state = FakeEngineState(images={spec.image: {"Id": DIGEST_IMAGE}})
    state.add_container_record(
        OTHER_CONTAINER_ID,
        spec.container_name,
        spec.to_engine_payload(),
        image_id=DIGEST_IMAGE,
    )
    wrong_labels = dict(spec.labels)
    wrong_labels["kora.worker.domain"] = "domain-other"

    with run_fake_engine(state) as server:
        client = EngineClient.from_path(server.socket_path)
        with pytest.raises(VerificationError, match="invalid_labels"):
            resolve_ambiguous_create(client, reserved, {})
        with pytest.raises(VerificationError, match="labels_digest_mismatch"):
            resolve_ambiguous_create(client, reserved, wrong_labels)
        before_lookup = len(state.requests)
        with pytest.raises(VerificationError, match="container_id_mismatch"):
            resolve_ambiguous_create(client, created, spec.labels)

    assert before_lookup == 0


@pytest.mark.parametrize("field_name", ["CapAdd", "Binds"])
def test_resolve_ambiguous_create_accepts_null_and_rejects_omitted_cap_add_and_binds(
    tmp_path: Path, field_name: str
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    record = registry.get(key)
    assert record is not None
    null_engine = InMemoryDockerEngine(images={spec.image: {"Id": DIGEST_IMAGE}})
    null_payload = spec.to_engine_payload()
    cast(JsonObject, null_payload["HostConfig"])[field_name] = None
    null_engine.add_container_record(
        CONTAINER_ID, spec.container_name, null_payload, image_id=DIGEST_IMAGE
    )
    omitted_engine = InMemoryDockerEngine(images={spec.image: {"Id": DIGEST_IMAGE}})
    omitted_payload = spec.to_engine_payload()
    cast(JsonObject, omitted_payload["HostConfig"]).pop(field_name)
    omitted_engine.add_container_record(
        CONTAINER_ID, spec.container_name, omitted_payload, image_id=DIGEST_IMAGE
    )
    bad_engine = InMemoryDockerEngine(images={spec.image: {"Id": DIGEST_IMAGE}})
    bad_payload = spec.to_engine_payload()
    cast(JsonObject, bad_payload["HostConfig"])[field_name] = ["unexpected"]
    bad_engine.add_container_record(
        CONTAINER_ID, spec.container_name, bad_payload, image_id=DIGEST_IMAGE
    )
    expected = (
        "extra_capabilities" if field_name == "CapAdd" else "forbidden_bind_mount"
    )

    resolved = resolve_ambiguous_create(null_engine, record, spec.labels)

    assert resolved == CONTAINER_ID
    with pytest.raises(VerificationError, match=expected):
        resolve_ambiguous_create(omitted_engine, record, spec.labels)
    with pytest.raises(VerificationError, match=expected):
        resolve_ambiguous_create(bad_engine, record, spec.labels)


def test_verify_termination_fails_closed_for_missing_or_symlink_cgroup_root(
    tmp_path: Path,
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    inspected = _make_inspected(spec)
    missing_root = tmp_path / "does-not-exist"
    real_root = tmp_path / "real-cgroup"
    real_root.mkdir()
    symlink_root = tmp_path / "linked-cgroup"
    os.symlink(real_root, symlink_root)

    with pytest.raises(VerificationError, match="cgroup_still_present"):
        verify_termination(inspected, record, spec.labels, cgroup_root=missing_root)
    with pytest.raises(VerificationError, match="cgroup_still_present"):
        verify_termination(inspected, record, spec.labels, cgroup_root=symlink_root)


@pytest.mark.parametrize("mode", ["omitted", "none"])
def test_verify_termination_rejects_missing_or_null_config_image(
    tmp_path: Path, mode: str
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    inspected = _make_inspected(spec)
    config = cast(JsonObject, inspected["Config"])
    if mode == "omitted":
        config.pop("Image")
    else:
        config["Image"] = None

    with pytest.raises(VerificationError, match="floating_image_ref"):
        verify_termination(inspected, record, spec.labels, cgroup_root=cgroup_root)


def test_verify_termination_accepts_bare_digest_config_image(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    inspected = _make_inspected(spec)
    cast(JsonObject, inspected["Config"])["Image"] = DIGEST_IMAGE

    evidence = verify_termination(
        inspected,
        record,
        spec.labels,
        cgroup_root=cgroup_root,
        verified_at="2026-12-19T21:00:06Z",
    )

    assert evidence.image_digest == DIGEST_IMAGE
    assert evidence.cgroup_absent is True


def test_verify_termination_rejects_zero_finished_at(tmp_path: Path) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    inspected = _make_inspected(spec, finished_at="0001-01-01T00:00:00Z")

    with pytest.raises(VerificationError, match="invalid_finished_at"):
        verify_termination(inspected, record, spec.labels, cgroup_root=cgroup_root)


@pytest.mark.parametrize(
    "bad_timestamp",
    [
        "2026-12-19T21:00:00",
        "2026-13-45T00:00:00Z",
        "0001-01-01T00:00:00+05:00",
        "9999-12-31T23:59:59-05:00",
        "2026-12-19T21:00:00.1234567890Z",
    ],
)
def test_verify_termination_rejects_invalid_and_overflow_timestamps(
    tmp_path: Path, bad_timestamp: str
) -> None:
    registry, key, spec = _setup_binding(tmp_path)
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    registry.record_created(key, container_id=CONTAINER_ID)
    record = registry.record_running(
        key, container_id=CONTAINER_ID, started_at=bad_timestamp
    )
    bad_started = _make_inspected(spec, started_at=bad_timestamp)
    bad_finished = _make_inspected(spec, finished_at=bad_timestamp)

    with pytest.raises(VerificationError, match="invalid_started_at"):
        verify_termination(bad_started, record, spec.labels, cgroup_root=cgroup_root)

    valid_registry, valid_key, valid_spec = _setup_binding(tmp_path / "valid")
    valid_registry.record_created(valid_key, container_id=CONTAINER_ID)
    valid_record = valid_registry.record_running(
        valid_key, container_id=CONTAINER_ID, started_at="2026-12-19T21:00:00Z"
    )
    with pytest.raises(VerificationError, match="invalid_finished_at"):
        verify_termination(
            bad_finished, valid_record, valid_spec.labels, cgroup_root=cgroup_root
        )
    valid_inspected = _make_inspected(valid_spec)
    with pytest.raises(VerificationError, match="invalid_verified_at"):
        verify_termination(
            valid_inspected,
            valid_record,
            valid_spec.labels,
            cgroup_root=cgroup_root,
            verified_at=bad_timestamp,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("after_get", [True, False])
@pytest.mark.parametrize(
    "drift",
    [
        "identity",
        "labels",
        "volume",
        "mount",
        "logging",
        "start",
        "state",
        "exit",
        "cgroup",
        "registry",
    ],
)
async def test_pre_and_post_inspection_fence_the_first_output_byte(
    tmp_path: Path, diagnostics: Capture, after_get: bool, drift: str
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics, finished=True)
    engine.calls.clear()
    info = engine.containers[CONTAINER_ID]
    state = cast(JsonObject, info["State"])

    def change() -> None:
        if drift == "identity":
            info["Image"] = DIGEST
        elif drift == "labels":
            cast(JsonObject, info["Config"])["Labels"] = {}
        elif drift == "volume":
            next(iter(engine.volumes.values()))["Labels"] = {}
        elif drift == "mount":
            cast(list[JsonObject], info["Mounts"])[0]["RW"] = False
        elif drift == "logging":
            cast(JsonObject, info["HostConfig"])["LogConfig"] = {"Type": "json-file"}
        elif drift == "start":
            state["StartedAt"] = "2026-12-19T21:00:01Z"
        elif drift == "state":
            state["Running"] = True
        elif drift == "exit":
            state["ExitCode"] = 1
        elif drift == "cgroup":
            cgroup_paths(CONTAINER_ID, Path(runtime.config.cgroup_root))[0].mkdir(
                parents=True
            )
        else:
            next(runtime.registry.root.glob("*.json")).unlink()

    if after_get:
        engine.after_get = change
    else:
        change()

    with pytest.raises(KoraProtocolError) as error:
        await anext(runtime.transfer_out(handle, "result.json", ctx))

    assert engine.calls.count(("get", CONTAINER_ID)) == int(after_get)
    assert "private-" not in str(error.value)
