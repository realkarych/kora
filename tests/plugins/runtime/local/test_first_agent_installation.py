import asyncio
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import TypeVar

import pytest

from kora.executor.launcher import run_sync
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.vcs.git.environment import git_environment
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import SystemClock
from kora.runner.native_io import observed
from kora.testing.seed_repository import create_seed_repository
from tests.plugins.runtime.local.first_agent_builder import witness_script
from tests.support.event_loop import turn

Result = TypeVar("Result")
HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[3]
GRAPH = PROJECT / "knowledge/specs/examples/restart-witness.ir.json"
ROLE_FILES = (
    "kora/__init__.py",
    "kora/plugins/harness/fake/adapter.py",
    "kora/plugins/harness/fake/script.py",
    "kora/plugins/runtime/local/runtime.py",
    "kora/plugins/runtime/local/spawn.py",
    "kora/plugins/runtime/local/supervisor.py",
    "kora/plugins/vcs/git/provider.py",
    "kora/runner/gate.py",
    "kora/runner/registry.py",
    "kora/testing/first_agent.py",
    "kora/testing/first_agent_installation.py",
    "kora/testing/first_agent_script.py",
    "kora/testing/runner.py",
    "kora/testing/script.py",
    "kora/testing/seed_checkout.py",
    "kora/testing/seed_repository.py",
)


def reference_manifest() -> str:
    members: list[dict[str, str | int]] = []
    for path in ROLE_FILES:
        data = (PROJECT / "src" / path).read_bytes()
        members.append(
            {
                "path": path,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    encoded = json.dumps(members, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(b"kora.installed-artifacts/1\0" + encoded).hexdigest()


def fixture_tools(home: Path) -> list[str]:
    paths = [Path("/usr/bin/git"), Path(sys.executable).resolve(strict=True)]
    if sys.platform == "darwin":
        locator = "/usr/bin/xcrun"
        found = run_sync(
            (locator, "--find", "git"),
            home,
            git_environment("/usr/bin/git", str(home), ()),
            10_000_000_000,
        )
        assert found.exit_code == 0
        paths.extend((Path(locator), Path(found.stdout.decode().strip()).resolve()))
    else:
        paths.append(Path("/usr/bin/prlimit"))
    pins: list[str] = []
    for path in paths:
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        pins.append(f"{digest} {path.stat().st_size} {path}")
    return pins


async def wait_for_comparison(task: asyncio.Task[Result]) -> Result:
    async with asyncio.timeout(60):
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await observed(task)
            task.result()
            raise


async def installed_comparison(root: Path, data: bytes) -> bytes:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(HERE / "first_agent_installation_child.py"),
        str(root),
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, diagnostic = await process.communicate(data)
    finally:
        await process.wait()
    if process.returncode != 0 or diagnostic:
        pytest.fail("isolated seed comparison failed or emitted diagnostics")
    return output


@pytest.mark.asyncio
async def test_cancelled_wait_retains_the_running_git_process(tmp_path: Path) -> None:
    git = "/usr/bin/git"
    process = await asyncio.create_subprocess_exec(
        git,
        "hash-object",
        "--stdin",
        env=git_environment(git, str(tmp_path), ()),
        cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdin is not None
    completion = asyncio.create_task(process.wait())
    waiting = asyncio.create_task(wait_for_comparison(completion))
    try:
        await turn()

        waiting.cancel()
        await turn()
        pending = (
            not waiting.done() and not completion.done() and process.returncode is None
        )
    finally:
        process.stdin.close()
        await process.wait()

    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert pending
    assert completion.result() == 0
    with pytest.raises(ChildProcessError):
        os.waitpid(process.pid, os.WNOHANG)


@pytest.mark.asyncio
async def test_installed_profile_retains_original_seed_before_claim(
    tmp_path: Path, record_testsuite_property: Callable[[str, object], None]
) -> None:
    root = tmp_path.resolve()
    manifest = reference_manifest()
    inputs = b"\n".join(
        (manifest.encode(), *[pin.encode() for pin in fixture_tools(root)], b"")
    )
    graph = GRAPH.read_bytes()
    script = witness_script()

    output = await wait_for_comparison(
        asyncio.create_task(installed_comparison(root, inputs + graph + script))
    )

    assert re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", output)
    assert not (root / "valid/first-agent/state").exists()
    assert not (root / "valid/first-agent/candidate").exists()
    record_testsuite_property(
        "first_agent_seed", f"{manifest} {output.decode('ascii')}"
    )


def test_seed_creation_refuses_private_home_collision_without_path(
    tmp_path: Path,
) -> None:
    with ExitStack() as held:
        parent = BoundCheckout.capture(tmp_path.resolve())
        held.callback(parent.close)
        root = parent.create_child(parent.path / "private-marker")
        held.callback(root.close)
        remote = root.create_child(root.path / "repository.git")
        held.callback(remote.close)
        (root.path / "home").write_bytes(b"private-input")

        with pytest.raises(KoraProtocolError) as failed:
            create_seed_repository(root, remote, SystemClock())

        assert failed.value.code == "testing_repository_failed"
        assert failed.value.details == {}
        assert "private" not in str(failed.value)
        assert failed.value.__suppress_context__
        assert not list(remote.path.iterdir())
