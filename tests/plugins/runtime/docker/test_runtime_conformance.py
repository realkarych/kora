from datetime import timedelta
from pathlib import Path

import pytest

from kora.conformance.common import Exercise
from kora.conformance.runtime import (
    kora_capture,
    kora_exercise,
    kora_provider,
    test_capabilities_are_frozen_and_consistent,
    test_config_schema_is_an_object_schema,
    test_failure_is_a_bounded_protocol_error,
    test_provider_logs_through_its_context,
)
from kora.plugins.runtime.docker import DockerRuntime, DockerRuntimeConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.runtime import Runtime
from tests.plugins.runtime.docker.memory_engine import InMemoryDockerEngine

IMAGE_DIGEST = "sha256:" + "a" * 64
IMAGE_REF = f"ghcr.io/realkarych/kora-worker@{IMAGE_DIGEST}"

__all__ = [
    "kora_capture",
    "kora_exercise",
    "kora_provider",
    "test_capabilities_are_frozen_and_consistent",
    "test_config_schema_is_an_object_schema",
    "test_failure_is_a_bounded_protocol_error",
    "test_provider_logs_through_its_context",
]


def _make_runtime(tmp_path: Path) -> DockerRuntime:
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir(exist_ok=True)
    config = DockerRuntimeConfiguration(
        socket_path=str(tmp_path / "docker.sock"),
        state_root=str(tmp_path / "bindings"),
        execution_domain_id="docker-conformance",
        worker_id="worker-1",
        incarnation_id="inc-1",
        lease_epoch=1,
        image=IMAGE_REF,
        user="65534:65534",
        entrypoint=("/usr/local/bin/python3", "-I"),
        pids_limit=16,
        memory_bytes=64 * 1024 * 1024,
        cgroup_root=str(cgroup_root),
    )
    engine = InMemoryDockerEngine(images={IMAGE_REF: {"Id": IMAGE_DIGEST}})
    return DockerRuntime(config, engine=engine)


@pytest.fixture
def kora_runtime_provider(tmp_path: Path) -> Runtime:
    provider: Runtime = _make_runtime(tmp_path)
    return provider


@pytest.fixture
def kora_runtime_exercise(tmp_path: Path) -> Exercise:
    runtime = _make_runtime(tmp_path)

    async def exercise(ctx: ProtocolContext, marker: str) -> object:
        return await runtime.retire(marker, timedelta(seconds=1), ctx)

    return exercise
