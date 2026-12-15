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

from kora.api.graph_deployment import PreparedDeployment
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import deployment_selection
from kora.executor.launcher import run_sync
from kora.ir.graph_json import ObjectReader
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.vcs.git.environment import git_environment
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import SystemClock
from kora.runner.native_io import observed
from kora.testing.seed_checkout import FIXTURE_TIMEOUT_NS
from kora.testing.seed_repository import (
    configured_seed_repository,
    create_seed_repository,
)
from tests.api.deployment_cases import (
    DEFAULT_POLICY,
    LOCAL_CAPABILITIES,
    SELECTORS,
    preparer,
)
from tests.plugins.runtime.local.first_agent_builder import witness_script
from tests.support.event_loop import turn
from tests.support.local_runners import short_directory

__all__ = ["preparer"]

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
    "kora/plugins/vcs/git/seed_objects.py",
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


async def installed_comparison(root: Path, sockets: Path, data: bytes) -> bytes:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(HERE / "first_agent_installation_child.py"),
        str(root),
        str(sockets),
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, diagnostic = await process.communicate(data)
    finally:
        await process.wait()
    return comparison_result(process.returncode, output, diagnostic)


def comparison_result(code: int | None, output: bytes, diagnostic: bytes) -> bytes:
    if code != 0:
        location = re.fullmatch(rb"child-line ([1-9][0-9]{0,3})", output)
        if code == 1 and not diagnostic and location is not None:
            pytest.fail(
                f"isolated seed comparison failed at child line {int(location[1])}",
                pytrace=False,
            )
        pytest.fail("isolated seed comparison failed", pytrace=False)
    if diagnostic:
        pytest.fail("isolated seed comparison emitted diagnostics", pytrace=False)
    if not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})? [0-9a-f]{64} 900", output):
        pytest.fail("invalid isolated seed comparison result", pytrace=False)
    return output


@pytest.mark.asyncio
async def test_isolated_failure_reports_only_its_own_line(tmp_path: Path) -> None:
    async def refused_message() -> str:
        with pytest.raises(pytest.fail.Exception) as refusal:
            await installed_comparison(
                tmp_path, tmp_path / "sockets", b"private input\n"
            )

        assert not refusal.value.pytrace
        return str(refusal.value)

    message = re.fullmatch(
        r"isolated seed comparison failed at child line ([1-9][0-9]{0,3})",
        await wait_for_comparison(asyncio.create_task(refused_message())),
    )
    assert message is not None
    source = (HERE / "first_agent_installation_child.py").read_text().splitlines()
    assert "manifest = bytes.fromhex(" in source[int(message[1]) - 1]


@pytest.mark.parametrize(
    ("code", "output", "diagnostic", "reason"),
    [
        (
            0,
            b"a" * 40 + b" " + b"b" * 64 + b" 900",
            b"private",
            "isolated seed comparison emitted diagnostics",
        ),
        (0, b"private", b"", "invalid isolated seed comparison result"),
        (0, b"a" * 40, b"", "invalid isolated seed comparison result"),
        (
            0,
            b"a" * 40 + b" " + b"b" * 64 + b" 901",
            b"",
            "invalid isolated seed comparison result",
        ),
        (1, b"child-line 123 private", b"", "isolated seed comparison failed"),
        (1, b"child-line 123", b"private", "isolated seed comparison failed"),
        (-9, b"child-line 123", b"", "isolated seed comparison failed"),
    ],
)
def test_comparison_refuses_untrusted_output(
    code: int, output: bytes, diagnostic: bytes, reason: str
) -> None:
    with pytest.raises(pytest.fail.Exception) as refusal:
        comparison_result(code, output, diagnostic)

    assert not refusal.value.pytrace
    assert str(refusal.value) == reason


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
    tmp_path: Path,
    preparer: DeploymentPreparer,
    record_testsuite_property: Callable[[str, object], None],
) -> None:
    root = tmp_path.resolve()
    manifest = reference_manifest()
    tools = fixture_tools(root)
    digest, size, executable = tools[1].split(" ", 2)
    record_testsuite_property("first_agent_interpreter", f"{size} {digest}")
    if (
        sys.platform == "linux"
        and os.uname().machine == "x86_64"
        and sys.implementation.name == "cpython"
        and sys.version_info == (3, 15, 0, "final", 0)
    ):
        assert Path(executable).name == "python3.15"
        assert int(size) == 33_871_032
        assert (
            digest == "610b28e9e2a4c0dc26e80c0f2b4f9601c379b955cce23755a75212fa984d36ce"
        )
    graph = GRAPH.read_bytes()
    script = witness_script()
    deployment = await preparer.prepare(
        ObjectReader(graph.decode(), allow_whitespace=True).object(),
        SELECTORS,
        deployment_selection("claude", LOCAL_CAPABILITIES),
        DEFAULT_POLICY,
    )
    assert isinstance(deployment, PreparedDeployment)
    digests = deployment.inputs.logical.digests
    expected = [
        digests.ir_digest,
        digests.execution_contract_digest,
        hashlib.sha256(
            (PROJECT / "src/kora/plugins/runtime/local/supervisor.py").read_bytes()
        ).hexdigest(),
        hashlib.sha256(
            (PROJECT / "src/kora/testing/runner.py").read_bytes()
        ).hexdigest(),
    ]
    inputs = "\n".join((manifest, *tools, *expected, "")).encode()

    with short_directory() as base:
        comparison = installed_comparison(
            root, base / "sockets", inputs + graph + script
        )
        output = await wait_for_comparison(asyncio.create_task(comparison))

    assert not (root / "valid/first-agent/state").exists()
    assert not (root / "valid/first-agent/candidate").exists()
    record_testsuite_property(
        "first_agent_seed", f"{manifest} {output.decode('ascii').split()[0]}"
    )
    record_testsuite_property(
        "held_profile", " ".join((*expected, output.decode("ascii")))
    )


@pytest.mark.asyncio
async def test_configured_seed_refuses_changes_to_either_remote_map(
    tmp_path: Path,
) -> None:
    with ExitStack() as held:
        root = BoundCheckout.capture(tmp_path.resolve())
        held.callback(root.close)
        remote = root.create_child(root.path / "repository.git")
        held.callback(remote.close)
        clock = SystemClock()
        cutoff = clock.monotonic_ns() + FIXTURE_TIMEOUT_NS

        def before_git(git: str) -> int:
            assert git == "/usr/bin/git"
            root.verify(root.path, cutoff, clock)
            remote.verify(remote.path, cutoff, clock)
            remaining = cutoff - clock.monotonic_ns()
            assert remaining > 0
            return remaining

        configured = configured_seed_repository(
            root, remote, clock, before_git=before_git
        )
        held.pop_all()
    try:
        configuration = configured.configuration.remotes
        provider = configured.provider.remotes
        assert configured.current()

        provider["extra"] = provider["local"]
        assert not configured.current()
        del provider["extra"]
        configuration["extra"] = configuration["local"]
        assert not configured.current()
        del configuration["extra"]
        configuration["local"] = configuration["local"].model_copy(
            update={"binding_revision": 2}
        )

        assert not configured.current()
    finally:
        await configured.checkout.close()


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
