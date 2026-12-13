import asyncio
import errno
import os
import shutil
import signal
import subprocess
import sys
import zlib
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import FrameType, TracebackType
from typing import cast

import pytest

from kora.executor.launcher import run_sync
from kora.models.first_agent import FirstAgentInstallation, FirstAgentProvider
from kora.protocols.errors import KoraProtocolError
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.testing.first_agent_installation import (
    FirstAgentProfile,
    TestTool,
    first_agent_seed,
)
from kora.testing.seed_checkout import DECOY_SCRIPT, FIXTURE_TIMEOUT_NS


def selection() -> FirstAgentInstallation:
    def role(index: int, version: str) -> FirstAgentProvider:
        return FirstAgentProvider(
            selection_id=f"01M5CJXHG0000000000000000{index}",
            selection_revision=index,
            implementation_version=version,
        )

    return FirstAgentInstallation(
        execution_domain_id="01M5CJXHG00000000000000000",
        runtime=role(1, "1"),
        vcs=role(2, "1"),
        harness=role(3, "fake-1"),
    )


def inputs() -> tuple[FirstAgentProfile, bytes, bytes]:
    stream = sys.stdin.buffer
    manifest = bytes.fromhex(stream.readline().decode("ascii").strip())
    tools: list[TestTool] = []
    for _ in range(4 if sys.platform == "darwin" else 3):
        digest, size, path = stream.readline().decode().rstrip().split(" ", 2)
        tools.append(TestTool(Path(path), int(size), bytes.fromhex(digest)))
    return (
        FirstAgentProfile(selection(), manifest, tuple(tools)),
        stream.read(1588),
        stream.read(),
    )


def assert_isolated() -> None:
    for name in (
        "kora.api",
        "kora.worker",
        "kora.plugins.harness.fake",
        "kora.plugins.runtime.local.supervisor",
        "kora.testing.local",
        "kora.testing.runner",
    ):
        assert name not in sys.modules


class SetupClock(SystemClock):
    elapsed_ns: int = 0

    def monotonic_ns(self) -> int:
        return self.elapsed_ns


@contextmanager
def observed_publication(
    parent: Path, expire: SetupClock | None = None
) -> Generator[None]:
    ref = parent / "first-agent/repository.git/refs/heads/kora"
    commands: list[str] = []
    children: list[subprocess.Popen[bytes]] = []
    budgets: list[int] = []

    def watch(frame: FrameType, event: str, result: object) -> None:
        if event != "return":
            return
        if frame.f_code is subprocess.run.__code__:
            children.append(frame.f_locals["process"])
        if frame.f_code is run_sync.__code__:
            argv = cast("tuple[str, ...]", frame.f_locals["argv"])
            command = "bare" if "--is-bare-repository" in argv else argv[1]
            commands.append(command)
            budgets.append(frame.f_locals["timeout_ns"])
            if command == "commit-tree" and expire is not None:
                with (ref.parents[2] / "config").open("a") as config:
                    config.write("\n[core]\n\tfilesRefLockTimeout = -1\n")
                ref.with_suffix(".lock").touch(exist_ok=False)
                expire.elapsed_ns = FIXTURE_TIMEOUT_NS - 1

    descriptors = set(os.listdir("/dev/fd"))
    previous = sys.getprofile()
    sys.setprofile(watch)
    try:
        yield
    finally:
        sys.setprofile(previous)

    expected: list[str] = ["--find"] if sys.platform == "darwin" else []
    expected.extend(
        (
            "init",
            "--version",
            "bare",
            "hash-object",
            "update-index",
            "write-tree",
            "commit-tree",
            "update-ref",
        )
    )
    if expire is None:
        expected.extend(("rev-parse", "rev-parse", "--version"))
        assert ref.is_file()
    else:
        assert budgets[-1] == 1
        assert children[-1].returncode == -signal.SIGKILL
        assert not ref.exists()
    assert commands == expected
    assert len(children) == len(commands)
    for process in children:
        assert process.returncode is not None
        with pytest.raises(ChildProcessError):
            os.waitpid(process.pid, os.WNOHANG)
    group = NativeIdentityReader().group(os.getpid())
    assert group.state == IdentityState.PRESENT
    assert [pid for pid, _ in group.members] == [os.getpid()]
    assert set(os.listdir("/dev/fd")) == descriptors


async def timed_out_publication(
    parent: Path, profile: FirstAgentProfile, graph: bytes, script: bytes
) -> None:
    parent.mkdir(mode=0o700)
    clock = SetupClock()

    with observed_publication(parent, clock):
        with pytest.raises(KoraProtocolError) as refused:
            async with first_agent_seed(parent, profile, graph, script, clock):
                pytest.fail("the expired ref update yielded a seed")

    assert refused.value.code == "testing_repository_failed"
    assert refused.value.details == {}
    assert refused.value.__suppress_context__


async def cancelled_exit(
    root: Path,
    profile: FirstAgentProfile,
    graph: bytes,
    script: bytes,
    clock: SystemClock,
) -> None:
    root.mkdir(mode=0o700)
    original: list[int] = []

    async def leave() -> None:
        async with first_agent_seed(root, profile, graph, script, clock):
            directory = root / "first-agent"
            watched = {
                directory.stat().st_ino,
                (directory / "repository.git").stat().st_ino,
            }
            for number in os.listdir("/dev/fd"):
                descriptor = int(number)
                try:
                    metadata = os.fstat(descriptor)
                except OSError as error:
                    if error.errno != errno.EBADF:
                        raise
                else:
                    if metadata.st_ino in watched:
                        original.append(descriptor)
            current = asyncio.current_task()
            assert current is not None
            asyncio.get_running_loop().call_soon(current.cancel)

    with observed_publication(root):
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(leave())

    assert len(original) == 2
    for descriptor in original:
        with pytest.raises(OSError, match=rf"^\[Errno {errno.EBADF}\]"):
            os.fstat(descriptor)


def check_tool_bounds(profile: FirstAgentProfile) -> None:
    limit = 32 * 1024 * 1024
    git, python = profile.tools[:2]
    assert replace(git, size=limit).read_limit("git", 3 * limit) == limit
    assert python.read_limit("python", python.size) == python.size
    remainder = 3 * limit - limit - 33_871_032
    last = replace(git, size=remainder)
    assert last.read_limit("prlimit", remainder) == remainder
    with pytest.raises(FirstAgentMismatch):
        replace(last, size=remainder + 1).read_limit("prlimit", remainder)
    with pytest.raises(FirstAgentMismatch):
        replace(git, size=limit + 1).read_limit("git", 3 * limit)
    with pytest.raises(FirstAgentMismatch):
        python.read_limit("python", python.size - 1)
    oversized = replace(python, size=33_871_032)
    for role, pin in (
        ("git", oversized),
        ("prlimit", oversized),
        ("python", replace(oversized, digest=bytes(32))),
        ("python", replace(oversized, size=oversized.size - 1)),
        ("python", replace(oversized, size=oversized.size + 1)),
        ("python", replace(oversized, path=python.path.with_name("other"))),
    ):
        with pytest.raises(FirstAgentMismatch):
            pin.read_limit(role, 3 * limit)


async def check(root: Path) -> str:
    profile, graph, script = inputs()
    clock = SystemClock()
    baseline = set(os.listdir("/dev/fd"))
    assert_isolated()
    check_tool_bounds(profile)
    wrong_member = replace(profile, role_manifest=bytes(32))
    wrong_tool = replace(profile.tools[0], digest=bytes(32))
    git, python, *helpers = profile.tools
    changed_tools = (
        replace(profile, tools=(python, git, *helpers)),
        *(
            replace(profile, tools=(git, changed, *helpers))
            for changed in (
                replace(python, size=python.size + 1),
                replace(python, digest=bytes(32)),
                replace(python, path=python.path.parent / "other" / python.path.name),
            )
        ),
    )
    wrong_adapter = profile.selection.harness.model_copy(
        update={"implementation_version": "fake-2"}
    )
    substitution = profile.selection.model_copy(update={"harness": wrong_adapter})
    for index, (candidate, actual_graph, actual_script) in enumerate(
        (
            (wrong_member, graph, script),
            (replace(profile, tools=(wrong_tool, *profile.tools[1:])), graph, script),
            *((changed, graph, script) for changed in changed_tools),
            (replace(profile, selection=substitution), graph, script),
            (profile, graph.replace(b"claude", b"unused"), script),
            (profile, graph, script.replace(b'"score":7', b'"score":9')),
            (profile, graph, DECOY_SCRIPT),
        )
    ):
        parent = root / str(index)
        parent.mkdir(mode=0o700)

        with pytest.raises(FirstAgentMismatch):
            async with first_agent_seed(
                parent, candidate, actual_graph, actual_script, clock
            ):
                pytest.fail("changed inputs reached the seed owner")

        assert not list((parent / "first-agent").iterdir())
        assert set(os.listdir("/dev/fd")) == baseline

    parent = root / "valid"
    parent.mkdir(mode=0o700)
    directory = parent / "first-agent"
    remote = directory / "repository.git"
    deadline = clock.monotonic_ns() + FIXTURE_TIMEOUT_NS
    async with first_agent_seed(parent, profile, graph, script, clock) as owner:
        seed = await owner.verify(profile, graph, script, deadline_ns=deadline)

        assert seed.profile == profile
        assert seed.graph_sha256 == sha256(graph).hexdigest()
        assert seed.script_sha256 == sha256(script).hexdigest()
        assert seed.remote.binding == "testing-local"
        assert seed.remote.binding_revision == 1
        assert seed.remote.credential_mode == "local_credential_free"
        assert seed.remote.principal.stable_id == "testing"
        assert seed.git_version >= (2, 43, 0)
        assert seed.repository.device == remote.stat().st_dev
        assert seed.repository.inode == remote.stat().st_ino
        assert seed.commit == seed.object_ids[0]
        assert len(set(seed.object_ids)) == 4
        assert (directory / "seed/script.json").read_bytes() == DECOY_SCRIPT != script
        assert set(p.name for p in directory.iterdir()) == {
            "repository.git",
            "home",
            "hooks",
            "seed",
        }
        original = (remote / "refs/heads/kora").read_text().strip()
        assert original == seed.commit
        (remote / "refs/heads/kora").unlink()
        (remote / "HEAD").write_text("ref: refs/heads/not-present\n")
        assert await owner.verify(profile, graph, script, deadline_ns=deadline) is seed
        for changed in changed_tools:
            with pytest.raises(FirstAgentMismatch):
                await owner.verify(changed, graph, script, deadline_ns=deadline)

        for key, role in (
            ("runtime", profile.selection.runtime),
            ("vcs", profile.selection.vcs),
            ("harness", profile.selection.harness),
        ):
            changed = role.model_copy(update={"selection_revision": 90})
            selected = profile.selection.model_copy(update={key: changed})
            with pytest.raises(FirstAgentMismatch):
                await owner.verify(
                    replace(profile, selection=selected),
                    graph,
                    script,
                    deadline_ns=deadline,
                )
        with pytest.raises(FirstAgentMismatch):
            await owner.verify(profile, graph, script, deadline_ns=clock.monotonic_ns())
        with pytest.raises(FirstAgentMismatch):
            await owner.verify(profile, graph, DECOY_SCRIPT, deadline_ns=deadline)

        script_id = seed.object_ids[-1]
        loose = remote / "objects" / script_id[:2] / script_id[2:]
        saved = loose.read_bytes()
        loose.unlink()
        with pytest.raises(KoraProtocolError) as missing:
            await owner.verify(profile, graph, script, deadline_ns=deadline)
        assert missing.value.code == "testing_seed_transfer_invalid"

        loose.write_bytes(zlib.compress(b"blob 4\0fake"))
        with pytest.raises(KoraProtocolError) as damaged:
            await owner.verify(profile, graph, script, deadline_ns=deadline)
        assert damaged.value.code == "testing_seed_transfer_invalid"
        loose.write_bytes(saved)

        alternate = remote / "objects/info/alternates"
        alternate.write_text(str(remote / "objects"))
        with pytest.raises(KoraProtocolError) as redirected:
            await owner.verify(profile, graph, script, deadline_ns=deadline)
        assert redirected.value.code == "testing_seed_binding_invalid"
        alternate.unlink()

        saved_remote = directory / "saved.git"
        remote.rename(saved_remote)
        shutil.copytree(saved_remote, remote)
        with pytest.raises(KoraProtocolError) as replaced:
            await owner.verify(profile, graph, script, deadline_ns=deadline)
        assert replaced.value.code == "testing_seed_binding_invalid"
        assert not (directory / "candidate").exists()
        assert_isolated()
    with pytest.raises(FirstAgentMismatch):
        await owner.verify(profile, graph, script, deadline_ns=deadline)
    assert set(os.listdir("/dev/fd")) == baseline
    await timed_out_publication(root / "timeout", profile, graph, script)
    await cancelled_exit(root / "cancelled", profile, graph, script, clock)
    assert set(os.listdir("/dev/fd")) == baseline
    return seed.commit


def report_failure(
    _kind: type[BaseException], _error: BaseException, trace: TracebackType | None
) -> None:
    line = 0
    while trace is not None:
        frame = trace.tb_frame
        if (
            frame.f_globals is globals()
            and frame.f_code.co_filename == check.__code__.co_filename
        ):
            line = trace.tb_lineno
        trace = trace.tb_next
    if 0 < line < 10_000:
        sys.stdout.write(f"child-line {line}")


if __name__ == "__main__":
    sys.excepthook = report_failure
    sys.stdout.write(asyncio.run(check(Path(sys.argv[1]))))
