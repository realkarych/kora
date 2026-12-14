import asyncio
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import zlib
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import FrameType, TracebackType
from typing import cast

import pytest

from kora.conformance.capture import captured
from kora.db.identifiers import IdentifierGenerator
from kora.executor.launcher import run_sync
from kora.models.first_agent import FirstAgentInstallation, FirstAgentProvider
from kora.observability import LoggingSettings
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.plugins.runtime.local.spool import SWEEP
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.runner.registry import COMPONENT
from kora.testing.first_agent_installation import (
    FirstAgentObservation,
    FirstAgentProfile,
    FirstAgentSeed,
    FirstAgentSeedOwner,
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


def inputs() -> tuple[FirstAgentProfile, tuple[str, ...], bytes, bytes]:
    stream = sys.stdin.buffer
    manifest = bytes.fromhex(stream.readline().decode("ascii").strip())
    tools: list[TestTool] = []
    for _ in range(4 if sys.platform == "darwin" else 3):
        digest, size, path = stream.readline().decode().rstrip().split(" ", 2)
        tools.append(TestTool(Path(path), int(size), bytes.fromhex(digest)))
    return (
        FirstAgentProfile(selection(), manifest, tuple(tools)),
        tuple(stream.readline().decode("ascii").strip() for _ in range(4)),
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
    owners: list[FirstAgentSeedOwner] = []

    async def leave() -> None:
        async with first_agent_seed(root, profile, graph, script, clock) as owner:
            owners.append(owner)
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
    with pytest.raises(FirstAgentMismatch):
        await owners[0].verify(
            profile,
            graph,
            script,
            deadline_ns=clock.monotonic_ns() + FIXTURE_TIMEOUT_NS,
        )
    for descriptor in original:
        with pytest.raises(OSError, match=rf"^\[Errno {errno.EBADF}\]"):
            os.fstat(descriptor)


@asynccontextmanager
async def local_runtime(
    root: Path, clock: SystemClock, *, first_grant: bool
) -> AsyncGenerator[LocalRuntime]:
    state = root / "state"
    with captured(COMPONENT, LoggingSettings(), "held-profile", clock.now) as capture:
        ctx = ProtocolContext(
            namespace_id="first-agent",
            run_id=None,
            attempt_id=None,
            logger=capture.diagnostics.logger(COMPONENT),
            secrets=None,
            secret_admission=None,
            request_digest=None,
            deadline=None,
            clock=clock,
            activity=NoActivity(),
        )
        runtime = await LocalRuntime.open(
            LocalRuntimeConfiguration(state_root=str(state)),
            ctx,
            socket_directory=Path(sys.argv[2]),
            new_identifier=IdentifierGenerator(clock.now).new,
            first_grant=first_grant,
        )
        try:
            yield runtime
        finally:
            await runtime.close()
        assert runtime.executor.joined
        assert runtime.releases.joined
        assert runtime.sweeps.joined
        assert not (state / "workspaces").exists()
        (sweep,) = capture.finish()
        timestamp = sweep.pop("timestamp")
        waited_ms = sweep.pop("waited_ms")
        assert isinstance(timestamp, str)
        assert timestamp.endswith("Z")
        assert isinstance(waited_ms, float)
        assert waited_ms >= 0
        assert sweep == {
            "schema_version": 1,
            "level": "INFO",
            "event": "runtime.local.spool_sweep",
            "message": SWEEP.message,
            "component": "runtime.local",
            "logger": "kora.runtime.local",
            "instance_id": "held-profile",
            "outcome": "complete",
        }


def expected_descriptor(seed: FirstAgentSeed, remote: Path) -> bytes:
    roles = (
        ("git", "python", "xcrun", "selected_git")
        if sys.platform == "darwin"
        else ("git", "python", "prlimit")
    )
    tools = [
        {
            "role": role,
            "path": str(pin.path),
            "size_bytes": pin.size,
            "sha256": pin.digest.hex(),
        }
        for role, pin in zip(roles, seed.profile.tools, strict=True)
    ]
    status = remote.stat()
    document = {
        "test_profile": "kora.testing.restart-witness/1",
        "role": "vcs",
        "name": "git",
        "implementation_version": "1",
        "fixture_manifest_sha256": seed.profile.role_manifest.hex(),
        "configuration": {
            "tool_path": ["/usr/bin", "/bin"],
            "identity": {"name": "kora", "email": "kora@example.invalid"},
            "change_requests": None,
            "remotes": {
                "local": {
                    "path": str(remote),
                    "binding": "testing-local",
                    "binding_revision": 1,
                    "credential_mode": "local_credential_free",
                    "principal": {
                        "provider_instance": "testing",
                        "stable_id": "testing",
                        "display_name": "testing",
                    },
                }
            },
        },
        "remote_pin": {"device": status.st_dev, "inode": status.st_ino},
        "git_version": list(seed.git_version),
        "tools": tools,
    }
    return json.dumps(
        document, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()


def check_observation(
    observation: FirstAgentObservation,
    expected: tuple[str, ...],
    runtime: LocalRuntime,
    seed: FirstAgentSeed,
    remote: Path,
) -> None:
    descriptor = expected_descriptor(seed, remote)
    witness = observation.witness
    repository = witness.repository
    assert 0 < len(descriptor) <= 16_384
    assert observation.vcs_descriptor == descriptor
    assert (
        repository.vcs_descriptor_sha256
        == sha256(b"kora.installed-selection/1\0" + descriptor).digest()
    )
    assert seed.commit.encode() not in descriptor
    assert observation.selection == seed.profile.selection
    assert observation.selection.execution_domain_id == runtime.execution_domain_id
    assert witness.profile_version == "kora.testing.restart-witness/1"
    assert witness.graph_sha256 == seed.graph_sha256 != witness.ir_digest
    assert witness.script_sha256 == seed.script_sha256
    assert (
        witness.ir_digest,
        witness.execution_contract_digest,
        witness.supervisor_sha256.hex(),
        observation.testing_entry_sha256.hex(),
    ) == expected
    assert witness.configured_harness == "claude"
    assert observation.selection.harness.implementation_version == "fake-1"
    assert witness.capabilities == runtime.capabilities()
    assert witness.capabilities.default_stall_after == timedelta(minutes=15)
    assert repository.repo == "local"
    assert repository.binding == "testing-local"
    assert repository.binding_revision == 1
    assert repository.credential_mode == "local_credential_free"
    assert repository.principal == ("testing", "testing", "testing")
    assert (repository.device, repository.inode) == (
        remote.stat().st_dev,
        remote.stat().st_ino,
    )
    assert repository.commit == seed.commit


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


def changed_tools(profile: FirstAgentProfile) -> tuple[FirstAgentProfile, ...]:
    git, python, *helpers = profile.tools
    return (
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


async def compare_profile(
    root: Path,
    runtime: LocalRuntime,
    profile: FirstAgentProfile,
    graph: bytes,
    script: bytes,
    clock: SystemClock,
    expected: tuple[str, ...],
) -> str:
    parent = root / "valid"
    parent.mkdir(mode=0o700)
    directory = parent / "first-agent"
    remote = directory / "repository.git"
    deadline = clock.monotonic_ns() + FIXTURE_TIMEOUT_NS
    with pytest.raises(FirstAgentMismatch):
        async with first_agent_seed(
            parent, profile, graph, script, clock, runtime=runtime
        ):
            pytest.fail("unrelated runtime domain reached the owner")
    selected_domain = profile.selection.model_copy(
        update={"execution_domain_id": runtime.execution_domain_id}
    )
    profile = replace(profile, selection=selected_domain)
    capabilities = runtime.capabilities()
    wrong_version = selected_domain.vcs.model_copy(
        update={"implementation_version": "2"}
    )
    changed = selected_domain.model_copy(update={"vcs": wrong_version})
    with pytest.raises(FirstAgentMismatch):
        async with first_agent_seed(
            parent,
            replace(profile, selection=changed),
            graph,
            script,
            clock,
            runtime=runtime,
        ):
            pytest.fail("unrelated provider version reached the owner")
    assert not directory.exists()
    async with first_agent_seed(
        parent, profile, graph, script, clock, runtime=runtime
    ) as owner:
        observation = await owner.verify_profile(
            profile, graph, script, capabilities=capabilities, deadline_ns=deadline
        )
        seed = await owner.verify(profile, graph, script, deadline_ns=deadline)
        check_observation(observation, expected, runtime, seed, remote)
        with pytest.raises(FirstAgentMismatch):
            await owner.verify_profile(
                profile,
                graph,
                script,
                capabilities=replace(
                    capabilities, default_stall_after=timedelta(seconds=1)
                ),
                deadline_ns=deadline,
            )
        cancelled = asyncio.create_task(
            owner.verify_profile(
                profile, graph, script, capabilities=capabilities, deadline_ns=deadline
            )
        )
        asyncio.get_running_loop().call_soon(cancelled.cancel)
        with pytest.raises(asyncio.CancelledError):
            await cancelled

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
        for substituted in changed_tools(profile):
            with pytest.raises(FirstAgentMismatch):
                await owner.verify(substituted, graph, script, deadline_ns=deadline)
            with pytest.raises(FirstAgentMismatch):
                await owner.verify_profile(
                    substituted,
                    graph,
                    script,
                    capabilities=capabilities,
                    deadline_ns=deadline,
                )
        assert (
            await owner.verify_profile(
                profile,
                graph,
                script,
                capabilities=capabilities,
                deadline_ns=deadline,
            )
            is observation
        )

        for key, role in (
            ("runtime", profile.selection.runtime),
            ("vcs", profile.selection.vcs),
            ("harness", profile.selection.harness),
        ):
            revision = role.model_copy(update={"selection_revision": 90})
            selected = profile.selection.model_copy(update={key: revision})
            with pytest.raises(FirstAgentMismatch):
                await owner.verify_profile(
                    replace(profile, selection=selected),
                    graph,
                    script,
                    capabilities=capabilities,
                    deadline_ns=deadline,
                )
        with pytest.raises(FirstAgentMismatch):
            await owner.verify_profile(
                profile,
                graph,
                script,
                capabilities=capabilities,
                deadline_ns=clock.monotonic_ns(),
            )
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
            await owner.verify_profile(
                profile, graph, script, capabilities=capabilities, deadline_ns=deadline
            )
        assert replaced.value.code == "testing_seed_binding_invalid"
        assert not (directory / "candidate").exists()
        assert_isolated()
        shutil.rmtree(remote)
        saved_remote.rename(remote)
        await runtime.close()
        with pytest.raises(FirstAgentMismatch):
            await owner.verify_profile(
                profile,
                graph,
                script,
                capabilities=capabilities,
                deadline_ns=deadline,
            )
    with pytest.raises(FirstAgentMismatch):
        await owner.verify(profile, graph, script, deadline_ns=deadline)
    witness = observation.witness
    digest = witness.repository.vcs_descriptor_sha256.hex()
    stall = witness.capabilities.default_stall_after.seconds
    return f"{seed.commit} {digest} {stall}"


async def check(root: Path) -> str:
    profile, expected, graph, script = inputs()
    clock = SystemClock()
    baseline = set(os.listdir("/dev/fd"))
    assert_isolated()
    check_tool_bounds(profile)
    wrong_member = replace(profile, role_manifest=bytes(32))
    wrong_tool = replace(profile.tools[0], digest=bytes(32))
    wrong_adapter = profile.selection.harness.model_copy(
        update={"implementation_version": "fake-2"}
    )
    substitution = profile.selection.model_copy(update={"harness": wrong_adapter})
    for index, (candidate, actual_graph, actual_script) in enumerate(
        (
            (wrong_member, graph, script),
            (replace(profile, tools=(wrong_tool, *profile.tools[1:])), graph, script),
            *((changed, graph, script) for changed in changed_tools(profile)),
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

    (root / "state").mkdir(mode=0o700)
    async with local_runtime(root, clock, first_grant=False) as legacy:
        domain = legacy.execution_domain_id
        same_domain = profile.selection.model_copy(
            update={"execution_domain_id": domain}
        )
        with pytest.raises(FirstAgentMismatch):
            async with first_agent_seed(
                root,
                replace(profile, selection=same_domain),
                graph,
                script,
                clock,
                runtime=legacy,
            ):
                pytest.fail("legacy runtime reached the profile")
        assert not (root / "first-agent").exists()
    async with local_runtime(root, clock, first_grant=True) as runtime:
        assert runtime.execution_domain_id == domain
        result = await compare_profile(
            root, runtime, profile, graph, script, clock, expected
        )
    assert set(os.listdir("/dev/fd")) == baseline
    await timed_out_publication(root / "timeout", profile, graph, script)
    await cancelled_exit(root / "cancelled", profile, graph, script, clock)
    assert set(os.listdir("/dev/fd")) == baseline
    assert_isolated()
    return result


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
