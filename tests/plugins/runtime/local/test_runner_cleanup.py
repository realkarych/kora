import sys
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.plugins.runtime.local.spawn import runner_command
from kora.protocols.identity import ProcessIdentity
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import live_identity
from tests.support.local_runners import (
    NEVER_READY,
    RunnerTarget,
    carriers,
    lingering_start,
    reap_runners,
    runner_pids,
    short_directory,
    stop_runner,
)
from tests.support.local_runtime import runtime_context, state_root


def test_runner_discovery_ignores_pytest_parent_and_unrelated_arguments(
    tmp_path: Path,
) -> None:
    root = state_root(tmp_path)
    sibling = root.with_name(root.name + "-other")
    suffix = ("attempt-1", "domain-1", "a" * 32)
    with carriers(
        (*NEVER_READY, "uv", "run", "pytest", f"--basetemp={root}"),
        (*NEVER_READY, "--basetemp", str(root)),
        (*NEVER_READY, str(sibling), *suffix),
        (*NEVER_READY, *runner_command(), str(root), *suffix),
        (
            sys.executable,
            "-I",
            "-c",
            "import signal\nsignal.pause()",
            str(root),
            *suffix,
        ),
    ) as others:
        discovered = runner_pids(root)

        assert discovered == ()
        assert reap_runners(root) == ()
        assert all(process.poll() is None for process in others)


def test_cleanup_rejects_reused_pid_even_with_identical_argv() -> None:
    reader = NativeIdentityReader()
    with carriers(NEVER_READY) as (process,):
        current = live_identity(reader, process.pid)
        stale = ProcessIdentity.model_validate(
            {**current.model_dump(), "start_time": current.start_time + 1}
        )
        target = RunnerTarget(stale, NEVER_READY)

        stopped = stop_runner(target, reader)

        assert not stopped
        assert live_identity(reader, process.pid) == current


@pytest.mark.asyncio
async def test_runner_cleanup_keeps_decoys_and_finds_a_detached_runner(
    tmp_path: Path, kora_capture: Capture
) -> None:
    base = tmp_path / "scope with spaces"
    base.mkdir(mode=0o700)
    root = state_root(base)
    sibling = base.with_name(base.name + "-other")
    sibling.mkdir(mode=0o700)
    with short_directory() as short:
        runtime, _, argv, pid = await lingering_start(
            root, short / "sockets", runtime_context(kora_capture)
        )
        await runtime.close()
        other, _, _, other_pid = await lingering_start(
            state_root(sibling), short / "other", runtime_context(kora_capture)
        )
        await other.close()
        with carriers(
            (*argv[:-1], "f" * 32),
            (*argv[:-3], "attempt-other", *argv[-2:]),
            (*argv, "extra"),
            (*argv[:-4], str(root) + "-other", *argv[-3:]),
        ) as others:
            discovered = runner_pids(base)
            killed = reap_runners(base)
            remaining = reap_runners(tmp_path)

            assert discovered == killed == (pid,)
            assert remaining == (other_pid,)
            assert runner_pids(root) == ()
            assert all(process.poll() is None for process in others)


@pytest.mark.asyncio
async def test_detached_runner_without_registry_fails_cleanup_without_a_signal(
    tmp_path: Path, kora_capture: Capture
) -> None:
    root = state_root(tmp_path)
    reader = NativeIdentityReader()
    with short_directory() as short:
        runtime, _, _, pid = await lingering_start(
            root, short / "sockets", runtime_context(kora_capture)
        )
        await runtime.close()
        original = live_identity(reader, pid)
        registry = root / "registry"
        saved = registry.rename(root / "saved")
        try:
            with pytest.raises(AssertionError, match="no verifiable registry entry"):
                reap_runners(tmp_path)
            survivor = live_identity(reader, pid)
        finally:
            saved.rename(registry)
            killed = reap_runners(root)

        assert survivor == original
        assert killed == (pid,)
