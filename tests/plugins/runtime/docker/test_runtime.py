import asyncio
import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError

from kora.conformance.capture import Capture, captured
from kora.ir.json import JsonObjectField
from kora.observability import CATALOG, LoggingSettings
from kora.plugins.runtime.docker import (
    BindingKey,
    BindingRegistry,
    BindingState,
    DockerRuntime,
    DockerRuntimeConfiguration,
)
from kora.plugins.runtime.docker.spec import JsonObject, compute_labels_digest
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import EvidenceScope
from kora.protocols.identity import Handle
from kora.protocols.loading import load_provider
from kora.protocols.metadata import ProtocolName
from kora.protocols.runtime import Runtime, Workload
from kora.protocols.time import SystemClock
from kora.protocols.vcs import CheckoutPlan, WorkspaceTarget
from tests.plugins.runtime.docker.memory_engine import InMemoryDockerEngine

TEST_COMPONENT = CATALOG.register_component("test.docker_runtime")
IMAGE_DIGEST = "sha256:" + "a" * 64
REQUEST_DIGEST = "sha256:" + "b" * 64
OTHER_REQUEST_DIGEST = "sha256:" + "e" * 64
CONTAINER_ID = "c" * 64
OTHER_CONTAINER_ID = "d" * 64
IMAGE_REF = f"ghcr.io/realkarych/kora-worker@{IMAGE_DIGEST}"
NONCE = "0123456789abcdef0123456789abcdef"


def _utc_now() -> datetime:
    return datetime(2026, 12, 19, 21, 0, 10, tzinfo=UTC)


def _make_config(
    tmp_path: Path,
    *,
    domain: str = "domain-1",
    worker_id: str = "worker-1",
    incarnation_id: str = "inc-1",
    lease_epoch: int = 1,
    cgroup_root: Path | None = None,
) -> DockerRuntimeConfiguration:
    cg = tmp_path / "cgroup" if cgroup_root is None else cgroup_root
    cg.mkdir(parents=True, exist_ok=True)
    return DockerRuntimeConfiguration(
        socket_path=str(tmp_path / "docker.sock"),
        state_root=str(tmp_path / "bindings"),
        execution_domain_id=domain,
        worker_id=worker_id,
        incarnation_id=incarnation_id,
        lease_epoch=lease_epoch,
        image=IMAGE_REF,
        user="65534:65534",
        entrypoint=("/usr/local/bin/python3", "-I"),
        pids_limit=16,
        memory_bytes=64 * 1024 * 1024,
        cgroup_root=str(cg),
    )


def _make_workload(
    *,
    attempt_id: str = "attempt-1",
    domain: str = "domain-1",
    dispatcher_id: str = "dispatcher-1",
    request_digest: str = REQUEST_DIGEST,
    env: dict[str, str] | None = None,
    secret_refs: dict[str, str] | None = None,
    harness_credentials: dict[str, str] | None = None,
) -> Workload:
    return Workload(
        attempt_id=attempt_id,
        execution_domain_id=domain,
        dispatcher_id=dispatcher_id,
        execution_request=JsonObjectField({}),
        execution_request_digest=request_digest,
        kind="command",
        resolved_config=JsonObjectField({}),
        workspace=WorkspaceTarget(root="/work", host_path=None),
        checkout=CheckoutPlan(steps=(), required_tools=(), credentials={}, files=()),
        publish=None,
        plan_executor="worker_host",
        env={} if env is None else env,
        secret_refs={} if secret_refs is None else secret_refs,
        harness_credentials=(
            {} if harness_credentials is None else harness_credentials
        ),
        artifact_inputs={},
        resources=(),
        limits=JsonObjectField({}),
        deadline=None,
        session_spec=None,
        dispatcher_process=None,
        checkout_request=None,
    )


def _make_context(capture_diag: Capture) -> ProtocolContext:
    return ProtocolContext(
        namespace_id="ns-1",
        run_id="run-1",
        attempt_id="attempt-1",
        logger=capture_diag.diagnostics.logger(TEST_COMPONENT),
        secrets=None,
        secret_admission=capture_diag.scope.admission(),
        request_digest=REQUEST_DIGEST,
        deadline=None,
        clock=SystemClock(),
        activity=NoActivity(),
    )


def _binding_key(config: DockerRuntimeConfiguration, workload: Workload) -> BindingKey:
    return BindingKey(
        attempt_id=workload.attempt_id,
        execution_domain_id=workload.execution_domain_id,
        worker_id=config.worker_id,
        incarnation_id=config.incarnation_id,
        lease_epoch=config.lease_epoch,
        dispatcher_id=workload.dispatcher_id,
        request_digest=workload.execution_request_digest,
    )


def test_installed_docker_provider_is_discoverable_without_a_daemon(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        metadata = load_provider(ProtocolName.RUNTIME, "docker", diag.diagnostics)
        diag.finish()

    assert metadata.implementation is DockerRuntime
    assert metadata.config_schema == DockerRuntimeConfiguration.model_json_schema()
    assert metadata.version == "1"
    assert not Path(config.state_root).exists()


@pytest.mark.asyncio
async def test_full_lifecycle_enforces_container_evidence_and_cleanup_order(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
        null_cap_add=True,
        null_binds=True,
        stop_oom_killed=True,
        stop_exit_code=137,
    )
    registry = BindingRegistry(Path(config.state_root))
    runtime: Runtime = DockerRuntime(config, engine=engine, registry=registry)
    workload = _make_workload(env={"KORA_MODE": "candidate"})
    key = _binding_key(config, workload)
    state_at_remove: list[BindingState | None] = []

    def record_state_before_remove(cid: str, vol: str) -> None:
        current = registry.get(key)
        state_at_remove.append(None if current is None else current.state)

    engine.on_remove = record_state_before_remove

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        target = await runtime.workspace_target(workload.attempt_id, ctx)
        handle = await runtime.submit(workload, ctx)
        created_record = registry.get(key)
        queued = await runtime.status(handle, ctx)
        await runtime.start(handle, ctx)
        running_record = registry.get(key)
        running = await runtime.status(handle, ctx)
        adopted = await runtime.adopt(handle, ctx)
        receipt = await runtime.retire(workload.attempt_id, timedelta(seconds=2), ctx)
        final_record = registry.get(key)
        done = await runtime.status(handle, ctx)
        await runtime.release(handle, ctx)
        retried_receipt = await runtime.retire(
            workload.attempt_id, timedelta(seconds=2), ctx
        )
        records = diag.finish()

    assert target == WorkspaceTarget(root="/work", host_path=None)
    assert created_record is not None
    assert created_record.state == BindingState.CREATED
    assert queued.state == "queued"
    assert running_record is not None
    assert running_record.state == BindingState.RUNNING
    assert running.state == "running"
    assert adopted.observational is True
    assert state_at_remove == [
        BindingState.TERMINATED,
        BindingState.CLEANED,
        BindingState.CLEANED,
    ]
    assert receipt.scope == EvidenceScope.CONTAINER_CGROUP_V2
    assert receipt.container is not None
    assert receipt.container.container_id == CONTAINER_ID
    assert receipt.container.oom_killed is True
    assert receipt.container.cgroup_absent is True
    assert receipt.container.restart_count == 0
    assert receipt.container.pid == 0
    assert receipt.container.labels.domain == "domain-1"
    assert receipt.container.labels.attempt == "attempt-1"
    assert receipt.container.labels.request_digest == REQUEST_DIGEST
    assert receipt.container.image_digest == IMAGE_DIGEST
    assert retried_receipt.container == receipt.container
    assert final_record is not None
    assert final_record.state == BindingState.CLEANED
    assert done.state == "exited"
    assert done.phase == "complete"
    assert CONTAINER_ID not in engine.containers
    assert key.volume_name() not in engine.volumes
    payload = engine.create_payloads[0]
    host = cast(JsonObject, payload["HostConfig"])
    assert host["NetworkMode"] == "none"
    assert host["PidMode"] == "private"
    assert host["IpcMode"] == "private"
    assert host["Privileged"] is False
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert host["CapAdd"] == []
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["RestartPolicy"] == {"Name": "no"}
    assert host["Binds"] == []
    assert payload["User"] == "65534:65534"
    assert payload["Env"] == ["KORA_MODE=candidate"]
    assert not any(call[0] == "pull" for call in engine.calls)
    assert any(event.get("event") == "runtime.docker.lifecycle" for event in records)


@pytest.mark.asyncio
async def test_release_refuses_before_termination_and_cancel_does_not_delete(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
        stop_oom_killed=False,
    )
    registry = BindingRegistry(Path(config.state_root))
    runtime = DockerRuntime(config, engine=engine, registry=registry)
    workload = _make_workload()
    key = _binding_key(config, workload)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await runtime.submit(workload, ctx)
        with pytest.raises(KoraProtocolError) as refused_created:
            await runtime.release(handle, ctx)
        await runtime.start(handle, ctx)
        with pytest.raises(KoraProtocolError) as refused_running:
            await runtime.release(handle, ctx)
        removes_before_cancel = [
            call for call in engine.calls if call[0] == "remove_container_and_volume"
        ]
        await runtime.cancel(handle, timedelta(seconds=1), ctx)
        after_cancel = registry.get(key)
        container_present_after_cancel = CONTAINER_ID in engine.containers
        volume_present_after_cancel = key.volume_name() in engine.volumes
        quiescence = await runtime.quiescence(handle, ctx)
        removes_after_cancel = [
            call for call in engine.calls if call[0] == "remove_container_and_volume"
        ]
        await runtime.release(handle, ctx)
        after_release = registry.get(key)

    assert refused_created.value.code == "termination_not_recorded"
    assert refused_running.value.code == "termination_not_recorded"
    assert removes_before_cancel == []
    assert removes_after_cancel == []
    assert after_cancel is not None
    assert after_cancel.state == BindingState.TERMINATED
    assert container_present_after_cancel is True
    assert volume_present_after_cancel is True
    assert quiescence.scope == EvidenceScope.CONTAINER_CGROUP_V2
    assert quiescence.container is not None
    assert quiescence.container.oom_killed is False
    assert after_release is not None
    assert after_release.state == BindingState.CLEANED
    assert CONTAINER_ID not in engine.containers
    assert key.volume_name() not in engine.volumes


@pytest.mark.asyncio
async def test_ambiguous_create_recovers_verified_container_or_retries_absent(
    tmp_path: Path,
) -> None:
    config_found = _make_config(tmp_path / "found")
    engine_found = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
        fail_create_after_commit=True,
    )
    runtime_found = DockerRuntime(config_found, engine=engine_found)
    workload = _make_workload()
    config_absent = _make_config(tmp_path / "absent")
    engine_absent = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=OTHER_CONTAINER_ID,
        fail_create_before_commit=True,
    )
    runtime_absent = DockerRuntime(config_absent, engine=engine_absent)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        with pytest.raises(KoraProtocolError) as amb_found:
            await runtime_found.submit(workload, ctx)
        recovered = await runtime_found.lookup(workload.attempt_id, ctx)
        resubmitted = await runtime_found.submit(workload, ctx)
        with pytest.raises(KoraProtocolError) as amb_absent:
            await runtime_absent.submit(workload, ctx)
        missing_lookup = await runtime_absent.lookup(workload.attempt_id, ctx)
        with pytest.raises(KoraProtocolError) as retire_unconfirmed:
            await runtime_absent.retire(workload.attempt_id, timedelta(seconds=1), ctx)
        created_after_retry = await runtime_absent.submit(workload, ctx)

    assert amb_found.value.code == "create_ambiguous"
    assert amb_found.value.retryable is True
    assert recovered is not None
    assert recovered.data["container_id"] == CONTAINER_ID
    assert resubmitted == recovered
    assert len(engine_found.create_payloads) == 1
    assert amb_absent.value.code == "create_ambiguous"
    assert missing_lookup is None
    assert retire_unconfirmed.value.code == "termination_unconfirmed"
    assert created_after_retry.data["container_id"] == OTHER_CONTAINER_ID
    assert len(engine_absent.create_payloads) == 2


@pytest.mark.asyncio
async def test_ambiguous_create_refuses_drifted_container(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
        fail_create_after_commit=True,
    )
    runtime = DockerRuntime(config, engine=engine)
    workload = _make_workload()

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        with pytest.raises(KoraProtocolError):
            await runtime.submit(workload, ctx)
        record = engine.containers[CONTAINER_ID]
        cast(JsonObject, record["HostConfig"])["NetworkMode"] = "bridge"
        with pytest.raises(KoraProtocolError) as drifted:
            await runtime.submit(workload, ctx)

    assert drifted.value.code == "unsafe_network_mode"
    assert not any(call[0] == "remove_container_and_volume" for call in engine.calls)


@pytest.mark.asyncio
async def test_restart_recovery_adopts_and_retires_running_container(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
    )
    first_runtime = DockerRuntime(config, engine=engine)
    workload = _make_workload()
    key = _binding_key(config, workload)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await first_runtime.submit(workload, ctx)
        engine.start_container(CONTAINER_ID)
        restarted_config = _make_config(tmp_path, incarnation_id="inc-2", lease_epoch=2)
        restarted_runtime = DockerRuntime(restarted_config, engine=engine)
        recovered = await restarted_runtime.lookup(workload.attempt_id, ctx)
        receipt = await restarted_runtime.retire(
            workload.attempt_id, timedelta(seconds=1), ctx
        )

    assert recovered == handle
    assert receipt.scope == EvidenceScope.CONTAINER_CGROUP_V2
    assert receipt.container is not None
    assert receipt.container.container_id == CONTAINER_ID
    persisted = BindingRegistry(Path(config.state_root)).get(key)
    assert persisted is not None
    assert persisted.state == BindingState.CLEANED


@pytest.mark.asyncio
async def test_termination_fails_closed_when_cgroup_present_or_root_invalid(
    tmp_path: Path,
) -> None:
    cg_present = tmp_path / "cg-present"
    docker_dir = cg_present / "docker" / CONTAINER_ID
    docker_dir.mkdir(parents=True)
    config = _make_config(tmp_path, cgroup_root=cg_present)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
    )
    runtime = DockerRuntime(config, engine=engine)
    workload = _make_workload()
    missing_root = tmp_path / "cg-missing"
    real_root = tmp_path / "cg-real"
    real_root.mkdir()
    symlink_root = tmp_path / "cg-link"
    os.symlink(real_root, symlink_root)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await runtime.submit(workload, ctx)
        await runtime.start(handle, ctx)
        with pytest.raises(KoraProtocolError) as present_err:
            await runtime.retire(workload.attempt_id, timedelta(seconds=1), ctx)
        missing_cfg = config.model_copy(update={"cgroup_root": str(missing_root)})
        missing_rt = DockerRuntime(missing_cfg, engine=engine)
        with pytest.raises(KoraProtocolError) as missing_err:
            await missing_rt.cancel(handle, timedelta(seconds=1), ctx)
        symlink_cfg = config.model_copy(update={"cgroup_root": str(symlink_root)})
        symlink_rt = DockerRuntime(symlink_cfg, engine=engine)
        with pytest.raises(KoraProtocolError) as symlink_err:
            await symlink_rt.quiescence(handle, ctx)

    assert present_err.value.code == "cgroup_still_present"
    assert missing_err.value.code == "cgroup_still_present"
    assert symlink_err.value.code == "cgroup_still_present"
    assert not any(call[0] == "remove_container_and_volume" for call in engine.calls)


@pytest.mark.asyncio
async def test_submission_refuses_a_preexisting_unrelated_volume(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    workload = _make_workload()
    volume = _binding_key(config, workload).volume_name()
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        volumes={volume: {"Name": volume, "Driver": "local", "Labels": {}}},
    )
    runtime = DockerRuntime(config, engine=engine)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        with pytest.raises(KoraProtocolError) as refused:
            await runtime.submit(workload, _make_context(diag))

    assert refused.value.code == "volume_mismatch"
    assert not engine.create_payloads
    assert volume in engine.volumes


@pytest.mark.asyncio
async def test_submit_refuses_missing_image_foreign_domain_secrets_and_drift(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    empty_engine = InMemoryDockerEngine(images={})
    empty_runtime = DockerRuntime(config, engine=empty_engine)
    wrong_digest_engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": "sha256:" + "9" * 64}}
    )
    wrong_digest_runtime = DockerRuntime(config, engine=wrong_digest_engine)
    good_engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
    )
    good_runtime = DockerRuntime(config, engine=good_engine)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        with pytest.raises(KoraProtocolError) as missing_img:
            await empty_runtime.submit(_make_workload(), ctx)
        with pytest.raises(KoraProtocolError) as bad_digest:
            await wrong_digest_runtime.submit(_make_workload(), ctx)
        with pytest.raises(KoraProtocolError) as bad_domain:
            await good_runtime.submit(_make_workload(domain="domain-2"), ctx)
        with pytest.raises(KoraProtocolError) as bad_attempt:
            await good_runtime.submit(_make_workload(attempt_id="a" * 65), ctx)
        with pytest.raises(KoraProtocolError) as has_secret:
            await good_runtime.submit(
                _make_workload(secret_refs={"API_KEY": "secret://env/API_KEY"}), ctx
            )
        with pytest.raises(KoraProtocolError) as has_creds:
            await good_runtime.submit(
                _make_workload(
                    harness_credentials={"TOKEN": "secret://env/HARNESS_TOKEN"}
                ),
                ctx,
            )
        await good_runtime.submit(_make_workload(attempt_id="attempt-1"), ctx)
        with pytest.raises(KoraProtocolError) as foreign_binding:
            await good_runtime.submit(
                _make_workload(
                    attempt_id="attempt-1",
                    request_digest=OTHER_REQUEST_DIGEST,
                ),
                ctx,
            )

    assert missing_img.value.code == "image_unavailable"
    assert bad_digest.value.code == "image_digest_mismatch"
    assert bad_domain.value.code == "domain_mismatch"
    assert bad_attempt.value.code == "attempt_invalid"
    assert has_secret.value.code == "unsupported"
    assert has_creds.value.code == "unsupported"
    assert foreign_binding.value.code == "binding_mismatch"


@pytest.mark.asyncio
async def test_handle_validation_and_unsupported_methods_fail_bounded(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
    )
    runtime = DockerRuntime(config, engine=engine)
    workload = _make_workload()
    content_marker = "SENSITIVE_MARKER_VALUE"

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await runtime.submit(workload, ctx)
        tampered = Handle(
            runtime="docker",
            attempt_id=handle.attempt_id,
            execution_domain_id=handle.execution_domain_id,
            host_hint=handle.host_hint,
            data=JsonObjectField({**dict(handle.data), "nonce": "f" * 32}),
        )
        foreign_runtime = Handle(
            runtime="local",
            attempt_id=handle.attempt_id,
            execution_domain_id=handle.execution_domain_id,
            host_hint=handle.host_hint,
            data=handle.data,
        )
        with pytest.raises(KoraProtocolError) as tampered_err:
            await runtime.status(tampered, ctx)
        with pytest.raises(KoraProtocolError) as foreign_err:
            await runtime.status(foreign_runtime, ctx)
        with pytest.raises(KoraProtocolError) as stream_err:
            async for _ in runtime.read_log(handle, "stdout", 0, ctx):
                pass
        with pytest.raises(KoraProtocolError) as hb_err:
            await runtime.heartbeat(handle, ctx)
        with pytest.raises(KoraProtocolError) as bad_grace:
            await runtime.cancel(handle, timedelta(seconds=-1), ctx)
        with pytest.raises(KoraProtocolError) as bad_id:
            await runtime.workspace_target(f"{content_marker}/bad", ctx)
        records = diag.finish()

    assert tampered_err.value.code == "handle_mismatch"
    assert foreign_err.value.code == "handle_mismatch"
    assert stream_err.value.code == "unsupported"
    assert hb_err.value.code == "unsupported"
    assert bad_grace.value.code == "invalid_grace"
    assert bad_id.value.code == "attempt_invalid"
    assert content_marker not in str(bad_id.value)
    assert all(content_marker not in json.dumps(record) for record in records)


@pytest.mark.asyncio
async def test_live_config_image_digest_only_accepted_and_floating_ref_rejected(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
    )
    runtime = DockerRuntime(config, engine=engine)
    workload = _make_workload()

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await runtime.submit(workload, ctx)
        cast(JsonObject, engine.containers[CONTAINER_ID]["Config"])["Image"] = (
            IMAGE_DIGEST
        )
        status_digest_only = await runtime.status(handle, ctx)
        cast(JsonObject, engine.containers[CONTAINER_ID]["Config"])["Image"] = (
            "python:3.11"
        )
        with pytest.raises(KoraProtocolError) as floating_err:
            await runtime.status(handle, ctx)

    assert status_digest_only.state == "queued"
    assert floating_err.value.code == "floating_image_ref"


@pytest.mark.asyncio
async def test_retire_refuses_ambiguous_bindings_for_same_attempt(
    tmp_path: Path,
) -> None:
    config = _make_config(tmp_path)
    registry = BindingRegistry(Path(config.state_root))
    engine = InMemoryDockerEngine(images={IMAGE_REF: {"Id": IMAGE_DIGEST}})
    runtime = DockerRuntime(config, engine=engine, registry=registry)
    labels_digest = compute_labels_digest({"k": "v"})
    first_key = BindingKey(
        attempt_id="attempt-1",
        execution_domain_id="domain-1",
        worker_id="worker-1",
        incarnation_id="inc-1",
        lease_epoch=1,
        dispatcher_id="dispatcher-1",
        request_digest=REQUEST_DIGEST,
    )
    second_key = BindingKey(
        attempt_id="attempt-1",
        execution_domain_id="domain-1",
        worker_id="worker-1",
        incarnation_id="inc-2",
        lease_epoch=2,
        dispatcher_id="dispatcher-1",
        request_digest=REQUEST_DIGEST,
    )
    registry.reserve(
        first_key,
        image_digest=IMAGE_DIGEST,
        volume_id=first_key.volume_name(),
        labels_digest=labels_digest,
        nonce=NONCE,
    )
    registry.reserve(
        second_key,
        image_digest=IMAGE_DIGEST,
        volume_id=second_key.volume_name(),
        labels_digest=labels_digest,
        nonce=NONCE,
    )

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        with pytest.raises(KoraProtocolError) as lookup_err:
            await runtime.lookup("attempt-1", ctx)
        with pytest.raises(KoraProtocolError) as retire_err:
            await runtime.retire("attempt-1", timedelta(seconds=1), ctx)

    assert lookup_err.value.code == "ambiguous_binding"
    assert retire_err.value.code == "ambiguous_binding"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("restart_count", "container_restarted"),
        ("started_at", "started_at_changed"),
        ("pid", "container_pid_active"),
        ("oom_killed", "invalid_oom_killed"),
    ],
)
async def test_retire_refuses_invalid_exit_states_without_deleting(
    tmp_path: Path, mutation: str, expected_code: str
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
    )
    runtime = DockerRuntime(config, engine=engine)
    workload = _make_workload()

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await runtime.submit(workload, ctx)
        await runtime.start(handle, ctx)

        def corrupt_on_stop(cid: str) -> None:
            record = engine.containers[cid]
            st = cast(JsonObject, record["State"])
            if mutation == "restart_count":
                record["RestartCount"] = 1
            elif mutation == "started_at":
                st["StartedAt"] = "2026-12-19T22:00:00Z"

        if mutation == "pid":
            record = engine.containers[CONTAINER_ID]
            st = cast(JsonObject, record["State"])
            st["Status"] = "exited"
            st["Pid"] = 42
            st["FinishedAt"] = "2026-12-19T21:00:05Z"
        elif mutation == "oom_killed":
            record = engine.containers[CONTAINER_ID]
            st = cast(JsonObject, record["State"])
            st["Status"] = "exited"
            st["Pid"] = 0
            st["FinishedAt"] = "2026-12-19T21:00:05Z"
            st["OOMKilled"] = "false"
        else:
            engine.on_stop = corrupt_on_stop
        with pytest.raises(KoraProtocolError) as err:
            await runtime.retire(workload.attempt_id, timedelta(seconds=1), ctx)

    assert err.value.code == expected_code
    assert not any(call[0] == "remove_container_and_volume" for call in engine.calls)
    assert CONTAINER_ID in engine.containers


@pytest.mark.asyncio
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
async def test_start_refuses_invalid_timestamp_before_persisting_running(
    tmp_path: Path, bad_timestamp: str
) -> None:
    config = _make_config(tmp_path)
    engine = InMemoryDockerEngine(
        images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
        next_container_id=CONTAINER_ID,
        started_at_value=bad_timestamp,
    )
    registry = BindingRegistry(Path(config.state_root))
    runtime = DockerRuntime(config, engine=engine, registry=registry)
    workload = _make_workload()
    key = _binding_key(config, workload)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        handle = await runtime.submit(workload, ctx)
        with pytest.raises(KoraProtocolError) as start_err:
            await runtime.start(handle, ctx)
        with pytest.raises(KoraProtocolError) as cancel_err:
            await runtime.cancel(handle, timedelta(seconds=1), ctx)

    assert start_err.value.code == "invalid_started_at"
    assert cancel_err.value.code == "invalid_started_at"
    record = registry.get(key)
    assert record is not None
    assert record.state == BindingState.CREATED
    assert record.started_at is None


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("image", "python:3.11"),
        ("user", "0:0"),
        ("timeout_seconds", float("nan")),
        ("timeout_seconds", float("inf")),
        ("timeout_seconds", -1.0),
    ],
)
def test_configuration_rejects_unsafe_values(
    tmp_path: Path, field_name: str, value: object
) -> None:
    base: dict[str, object] = {
        "socket_path": str(tmp_path / "docker.sock"),
        "state_root": str(tmp_path / "bindings"),
        "execution_domain_id": "domain-1",
        "worker_id": "worker-1",
        "incarnation_id": "inc-1",
        "lease_epoch": 1,
        "image": IMAGE_REF,
        "user": "65534:65534",
        "entrypoint": ("/usr/local/bin/python3", "-I"),
        "pids_limit": 16,
        "memory_bytes": 64 * 1024 * 1024,
        "cgroup_root": str(tmp_path / "cgroup"),
    }
    base[field_name] = value

    with pytest.raises(ValidationError):
        DockerRuntimeConfiguration.model_validate(base)


def test_concurrent_submit_enforces_single_binding_per_attempt(tmp_path: Path) -> None:
    cfg_one = _make_config(tmp_path, incarnation_id="inc-1", lease_epoch=1)
    cfg_two = _make_config(tmp_path, incarnation_id="inc-2", lease_epoch=2)
    registry = BindingRegistry(Path(cfg_one.state_root))
    engine = InMemoryDockerEngine(images={IMAGE_REF: {"Id": IMAGE_DIGEST}})
    rt_one = DockerRuntime(cfg_one, engine=engine, registry=registry)
    rt_two = DockerRuntime(cfg_two, engine=engine, registry=registry)
    wl_one = _make_workload(request_digest=REQUEST_DIGEST)
    wl_two = _make_workload(request_digest=OTHER_REQUEST_DIGEST)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    outcome_lock = threading.Lock()

    def run_submit(rt: DockerRuntime, wl: Workload, ctx: ProtocolContext) -> None:
        barrier.wait(timeout=5)
        try:
            asyncio.run(rt.submit(wl, ctx))
            result = "ok"
        except KoraProtocolError as error:
            result = error.code
        with outcome_lock:
            outcomes.append(result)

    with captured(TEST_COMPONENT, LoggingSettings(), "inst", _utc_now) as diag:
        ctx = _make_context(diag)
        t1 = threading.Thread(target=run_submit, args=(rt_one, wl_one, ctx))
        t2 = threading.Thread(target=run_submit, args=(rt_two, wl_two, ctx))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert sorted(outcomes) == ["binding_mismatch", "ok"]
    assert len(engine.containers) == 1
    assert len(engine.create_payloads) == 1
