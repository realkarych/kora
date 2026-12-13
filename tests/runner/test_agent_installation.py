import asyncio
import json
import os
import threading
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Final

import pytest

from kora.conformance.capture import Capture, Pipe
from kora.observability import LoggingSettings, configure_process
from kora.standalone._agent_files import (
    CHUNK_SIZE,
    MAX_MEMBER_SIZE,
    MAX_MEMBERS,
    MAX_NATIVE_SIZE,
    FileComparison,
)
from kora.standalone.agent_installation import (
    COMPONENT,
    VERIFICATION_NS,
    AgentFiles,
    AgentInstallation,
    InstallationRefused,
    PackageMember,
    Reason,
)
from tests.plugins.runtime.local.frames_support import StepClock, TickingClock
from tests.support.observability import FakeClock

MARKER: Final = "private-input-2268"
BODY: Final = MARKER.encode()
PIN: Final = sha256(BODY).digest()
MEMBERS: Final = (
    "kora-1.dist-info/METADATA",
    "kora-1.dist-info/WHEEL",
    "kora-1.dist-info/entry_points.txt",
    "kora/__init__.py",
    "kora/plugins/harness/fake/adapter.py",
    "kora/plugins/runtime/local/runtime.py",
    "kora/plugins/runtime/local/spawn.py",
    "kora/plugins/runtime/local/supervisor.py",
    "kora/plugins/vcs/git/provider.py",
    "kora/testing/runner.py",
    "kora/testing/script.py",
)


def inventory(members: tuple[PackageMember, ...]) -> bytes:
    rows = [
        {"size_bytes": row.size_bytes, "sha256": row.digest.hex(), "path": row.path}
        for row in members
    ]
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return sha256(b"kora.installed-artifacts/1\0" + payload).digest()


def reference(root: Path) -> AgentFiles:
    members = tuple(PackageMember(name, len(BODY), PIN) for name in MEMBERS)
    return AgentFiles(
        str(root / MARKER),
        PIN,
        str(root / "library"),
        PIN,
        str(root),
        members,
        inventory(members),
    )


def comparison() -> FileComparison:
    clock = StepClock()
    return FileComparison(
        clock, clock.monotonic_ns() + VERIFICATION_NS, threading.Event()
    )


def refusal(owner: AgentInstallation) -> Reason:
    with pytest.raises(InstallationRefused) as refused:
        owner.require_live()
    return refused.value.reason


def test_real_file_comparison_counts_only_matched_members(tmp_path: Path) -> None:
    body = BODY * CHUNK_SIZE
    (tmp_path / "module").write_bytes(body)
    (tmp_path / "empty").touch()
    files = (
        PackageMember("empty", 0, sha256(b"").digest()),
        PackageMember("module", len(body), sha256(body).digest()),
    )
    work = comparison()
    before = set(os.listdir("/dev/fd"))

    with work.directory(tmp_path.resolve().parts[1:]) as parent:
        work.package(parent, files)

    assert work.checked_files == 2
    assert work.checked_bytes == len(body)
    assert set(os.listdir("/dev/fd")) == before


@pytest.mark.parametrize("change", ["bytes", "short", "long", "symlink", "fifo"])
def test_changed_package_file_is_refused_and_released(
    tmp_path: Path, change: str
) -> None:
    path = tmp_path / "module"
    if change == "symlink":
        (tmp_path / "copy").write_bytes(BODY)
        path.symlink_to(tmp_path / "copy")
    elif change == "fifo":
        os.mkfifo(path)
    else:
        path.write_bytes(
            {"bytes": BODY[::-1], "short": BODY[:-1], "long": BODY * 2}[change]
        )
    member = PackageMember(path.name, len(BODY), PIN)
    work = comparison()
    before = set(os.listdir("/dev/fd"))

    with (
        pytest.raises(InstallationRefused) as refused,
        work.directory(tmp_path.resolve().parts[1:]) as parent,
    ):
        work.package(parent, (member,))

    assert refused.value.reason == Reason.PACKAGE
    assert (work.checked_files, work.checked_bytes) == (0, 0)
    assert set(os.listdir("/dev/fd")) == before


def test_native_size_refuses_before_read(tmp_path: Path) -> None:
    path = tmp_path / "tool"
    with path.open("wb") as stream:
        stream.truncate(MAX_NATIVE_SIZE + 1)
    clock = TickingClock(1)
    work = FileComparison(clock, clock.monotonic_ns() + 2, threading.Event())

    with (
        pytest.raises(InstallationRefused) as refused,
        comparison().directory(tmp_path.resolve().parts[1:]) as parent,
    ):
        work.read(parent, path.name, PIN, Reason.INTERPRETER)

    assert refused.value.reason == Reason.INTERPRETER
    assert work.checked_bytes == 0


@pytest.mark.parametrize(
    "name",
    [
        "kora/../other",
        "kora//file",
        "kora/./file",
        "kora/invalid\0",
        "/kora/test",
        "kora/TESTING/runner.py",
        "kora-2.dist-info/METADATA",
        "kora/" + "x" * 252,
        "kora/" + "x/" * 11 + "file",
    ],
)
def test_reference_rejects_noncanonical_member(tmp_path: Path, name: str) -> None:
    files = reference(tmp_path)
    members = (*files.members, PackageMember(name, len(BODY), PIN))
    ordered = tuple(sorted(members, key=lambda member: member.path))
    bad = replace(files, members=ordered, manifest_sha256=inventory(ordered))

    with pytest.raises(InstallationRefused) as refused:
        comparison().check_reference(bad)

    assert refused.value.reason == Reason.REFERENCE


def test_closed_reference_requires_entire_ordered_inventory(tmp_path: Path) -> None:
    files = reference(tmp_path)
    members = files.members
    valid = replace(members[0], size_bytes=MAX_MEMBER_SIZE)
    changed = (valid, *members[1:])
    invalid = (
        members[1:],
        members[:-1],
        (*members, members[-1]),
        members[::-1],
        (replace(valid, size_bytes=MAX_MEMBER_SIZE + 1), *members[1:]),
        (replace(valid, size_bytes=-1), *members[1:]),
        (replace(valid, size_bytes=True), *members[1:]),
        (replace(valid, digest=PIN[:-1]), *members[1:]),
        tuple(replace(member, size_bytes=MAX_MEMBER_SIZE) for member in members),
    )
    work = comparison()

    work.check_reference(
        replace(files, members=changed, manifest_sha256=inventory(changed))
    )
    with pytest.raises(InstallationRefused) as stale:
        work.check_reference(replace(files, members=changed))
    for rows in invalid:
        with pytest.raises(InstallationRefused) as refused:
            work.check_reference(
                replace(files, members=rows, manifest_sha256=inventory(rows))
            )
        assert refused.value.reason == Reason.REFERENCE

    assert stale.value.reason == Reason.REFERENCE
    assert work.checked_files == 0


def test_manifest_admission_bounds_file_count_and_aggregate_names(
    tmp_path: Path,
) -> None:
    files = reference(tmp_path)
    remaining = MAX_MEMBERS - len(files.members)
    rows = files.members + tuple(
        PackageMember(f"kora/z{number:04}", 0, PIN) for number in range(remaining)
    )
    one_over = (*rows, PackageMember("kora/zz", 0, PIN))
    long_names = files.members + tuple(
        replace(row, path=row.path + "z" * 128) for row in rows[len(files.members) :]
    )
    work = comparison()

    work.check_reference(replace(files, members=rows, manifest_sha256=inventory(rows)))
    with pytest.raises(InstallationRefused) as excess:
        work.check_reference(
            replace(files, members=one_over, manifest_sha256=inventory(one_over))
        )
    with pytest.raises(InstallationRefused) as paths:
        work.check_reference(
            replace(files, members=long_names, manifest_sha256=inventory(long_names))
        )

    assert excess.value.reason == paths.value.reason == Reason.REFERENCE
    assert work.checked_files == 0


def test_held_ancestor_replacement_is_detected_before_release(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    site = root / "site"
    site.mkdir()
    replacement = root / "replacement"
    replacement.mkdir()
    work = comparison()
    before = set(os.listdir("/dev/fd"))

    with pytest.raises(InstallationRefused) as refused, work.directory(site.parts[1:]):
        replacement.replace(site)

    assert refused.value.reason == Reason.LOCATION
    assert set(os.listdir("/dev/fd")) == before


@pytest.mark.asyncio
async def test_missing_reference_never_admits_live_guard(kora_capture: Capture) -> None:
    owner = AgentInstallation(StepClock(), kora_capture.diagnostics)
    initial = refusal(owner)

    with pytest.raises(InstallationRefused) as denied:
        await owner.verify(None)

    assert initial == Reason.UNCHECKED
    assert denied.value.reason == refusal(owner) == Reason.REFERENCE


@pytest.mark.asyncio
async def test_ancestors_and_paths_cannot_redirect_verification(
    tmp_path: Path, kora_capture: Capture
) -> None:
    root = tmp_path.resolve()
    (root / "alias").symlink_to(root, target_is_directory=True)
    owner = AgentInstallation(StepClock(), kora_capture.diagnostics)
    files = reference(root)
    before = set(os.listdir("/dev/fd"))

    with (
        pytest.raises(OSError, match="alias"),
        comparison().directory((root / "alias").parts[1:]),
    ):
        pytest.fail("entered a directory through a symbolic link")
    with pytest.raises(InstallationRefused) as link:
        await owner.verify(replace(files, interpreter=str(root / "alias" / MARKER)))
    with pytest.raises(InstallationRefused) as relative:
        await owner.verify(replace(files, site="../unselected"))

    assert link.value.reason == Reason.INTERPRETER
    assert relative.value.reason == refusal(owner) == Reason.LOCATION
    assert set(os.listdir("/dev/fd")) == before


def test_unavailable_join_keeps_installation_closed(
    tmp_path: Path, kora_capture: Capture
) -> None:
    clock = HeldClock()
    clock.release.set()
    owner = AgentInstallation(clock, kora_capture.diagnostics)
    files = reference(tmp_path.resolve())

    async def verify_during_shutdown() -> None:
        await asyncio.get_running_loop().shutdown_default_executor()
        with pytest.raises(InstallationRefused) as failed:
            await owner.verify(files)
        with pytest.raises(InstallationRefused) as retry:
            await owner.verify(None)
        with pytest.raises(InstallationRefused) as shutdown:
            await owner.close()

        assert failed.value.reason == retry.value.reason == Reason.UNSETTLED
        assert shutdown.value.reason == Reason.UNSETTLED

    asyncio.run(verify_during_shutdown())
    worker = clock.worker
    records = kora_capture.finish()

    assert worker is not None
    worker.join(5)
    assert not worker.is_alive()
    assert refusal(owner) == Reason.UNSETTLED
    assert [row["reason"] for row in records] == ["unsettled", "unsettled"]
    assert all(row["checked_files"] == row["checked_bytes"] == 0 for row in records)


@pytest.mark.asyncio
async def test_installation_diagnostics_exclude_file_content(
    tmp_path: Path, kora_capture: Capture
) -> None:
    root = tmp_path.resolve()
    (root / MARKER).write_bytes(BODY)
    owner = AgentInstallation(StepClock(), kora_capture.diagnostics)

    with pytest.raises(InstallationRefused) as denied:
        await owner.verify(reference(root))
    guard = refusal(owner)
    records = kora_capture.finish()

    assert denied.value.reason == guard == Reason.INTERPRETER
    assert len(records) == 1
    record = records[0]
    assert record["component"] == COMPONENT
    assert record["event"] == "standalone.agent_installation.refused"
    assert record["level"] == "WARNING"
    assert record["reason"] == "interpreter"
    assert record["checked_files"] == record["checked_bytes"] == 0
    text = json.dumps(records)
    assert MARKER not in text
    assert str(root) not in text
    assert PIN.hex() not in text


@pytest.mark.asyncio
async def test_installation_survives_broken_sink(tmp_path: Path) -> None:
    pipe = Pipe.open()
    pipe.close_read_end()
    diagnostics = configure_process(
        COMPONENT, LoggingSettings(), "agent-check", FakeClock().now, pipe.write_end
    )
    owner = AgentInstallation(StepClock(), diagnostics)

    try:
        with pytest.raises(InstallationRefused) as refused:
            await owner.verify(reference(tmp_path.resolve()))
        await owner.close()
    finally:
        drained = diagnostics.shutdown()
        pipe.release()

    assert refused.value.reason == Reason.INTERPRETER
    assert refusal(owner) == Reason.STOPPED
    assert diagnostics.snapshot().sink_failed
    assert drained
    assert not diagnostics.writer_is_alive()


@pytest.mark.asyncio
async def test_comparison_deadline_is_absolute(
    tmp_path: Path, kora_capture: Capture
) -> None:
    clock = TickingClock(VERIFICATION_NS)
    owner = AgentInstallation(clock, kora_capture.diagnostics)

    with pytest.raises(InstallationRefused) as refused:
        await owner.verify(reference(tmp_path))

    assert refused.value.reason == refusal(owner) == Reason.DEADLINE


class HeldClock(StepClock):
    def __init__(self) -> None:
        super().__init__()
        self.caller = threading.current_thread()
        self.worker: threading.Thread | None = None
        self.entered = threading.Event()
        self.release = threading.Event()

    def monotonic_ns(self) -> int:
        if threading.current_thread() is not self.caller:
            self.worker = threading.current_thread()
            self.entered.set()
            if not self.release.wait(10):
                raise TimeoutError
        return super().monotonic_ns()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_comparison_holds_slot_and_joins_on_stop(
    tmp_path: Path, kora_capture: Capture, cancel: bool
) -> None:
    clock = HeldClock()
    owner = AgentInstallation(clock, kora_capture.diagnostics)
    check = asyncio.create_task(owner.verify(reference(tmp_path)))
    closing = asyncio.Event()

    async def close() -> None:
        closing.set()
        await owner.close()

    try:
        assert await asyncio.to_thread(clock.entered.wait, 5)
        if cancel:
            check.cancel()
        shutdown = asyncio.create_task(close())
        await closing.wait()
        with pytest.raises(InstallationRefused) as busy:
            await owner.verify(None)
        assert not check.done()
        assert not shutdown.done()
        assert clock.worker is not None
        assert clock.worker.is_alive()
    finally:
        clock.release.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await check
    else:
        with pytest.raises(InstallationRefused) as refused:
            await check
        assert refused.value.reason == Reason.STOPPED
    await shutdown
    with pytest.raises(InstallationRefused) as denied:
        await owner.verify(None)

    assert busy.value.reason == Reason.BUSY
    assert not clock.worker.is_alive()
    assert denied.value.reason == refusal(owner) == Reason.STOPPED
