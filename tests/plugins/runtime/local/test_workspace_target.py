import errno
import os
import plistlib
import re
import stat
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Generator
from contextlib import contextmanager
from itertools import pairwise
from pathlib import Path

import pytest
from pydantic import BaseModel, Field, StrictStr

from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.workspace_target import (
    MAX_OPERATION_NAMES,
    MAX_VISIT_NAMES,
    AbsentMutationProof,
    ExistingMutationProof,
    PhysicalFileKey,
    TargetAccess,
    TargetRefusal,
    WorkspaceNameBudget,
    WorkspaceTarget,
    WorkspaceTargetError,
    WorkspaceTargetProof,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.filesystem import filesystem_kind
from tests.plugins.runtime.local.frames_support import StepClock
from tests.plugins.storage.pressure_images import DiskEntity
from tests.support.local_runtime import open_descriptors


def native_key(metadata: os.stat_result) -> PhysicalFileKey:
    return PhysicalFileKey(
        device=metadata.st_dev, inode=metadata.st_ino, owner_uid=metadata.st_uid
    )


def native_file_key(path: Path) -> PhysicalFileKey:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return native_key(os.fstat(descriptor))
    finally:
        os.close(descriptor)


def checkout_path(parent: Path) -> Path:
    root = parent / "checkout"
    root.mkdir(mode=0o700, parents=True)
    return root


class ObservedWorkspaceTarget(WorkspaceTarget):
    def __init__(
        self,
        checkout: BoundCheckout,
        cutoff: int,
        clock: Clock,
        charges: list[tuple[int, int]],
        *,
        check_live: Callable[[], None] | None,
    ) -> None:
        self._charges = charges
        super().__init__(checkout, cutoff, clock, check_live=check_live)

    def _exact(self, parent: int, name: str) -> bool:
        before = self._name_budget.remaining
        found = super()._exact(parent, name)
        self._charges.append((before, self._name_budget.remaining))
        return found


@contextmanager
def owned_target(
    root: Path,
    *,
    clock: Clock | None = None,
    cutoff: int | None = None,
    check_live: Callable[[], None] | None = None,
    name_charges: list[tuple[int, int]] | None = None,
) -> Generator[WorkspaceTarget]:
    clock = SystemClock() if clock is None else clock
    held = BoundCheckout.capture(root)
    try:
        cutoff = clock.monotonic_ns() + 10_000_000_000 if cutoff is None else cutoff
        if name_charges is None:
            owner = WorkspaceTarget(held, cutoff, clock, check_live=check_live)
        else:
            owner = ObservedWorkspaceTarget(
                held, cutoff, clock, name_charges, check_live=check_live
            )
        try:
            yield owner
        finally:
            owner.close()
    finally:
        held.close()


def test_workspace_target_matches_independent_evidence_and_holds_descriptor(
    tmp_path: Path,
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "a").mkdir()
    file = root / "a" / "actual name"
    file.write_bytes(b"\xff" * 8193)
    (root / "alias").symlink_to(file)
    (root / "a" / "relative").symlink_to("../a/actual name")
    physical = native_file_key(file)
    expected = WorkspaceTargetProof(
        lexical="alias", resolved="a/actual name", key=physical
    )
    before = open_descriptors()

    with owned_target(root) as owner:
        proof = owner.prepare(str(root / "alias"), expected=expected)
        held = owner.revalidate()
        opened = native_key(os.fstat(held))
        root_key = owner.root.key
    with owned_target(root) as owner:
        relative = owner.prepare("a/relative")
        relative_key = native_key(os.fstat(owner.revalidate()))

    assert proof == expected
    assert opened == physical
    assert root_key == native_key(root.stat())
    assert relative == WorkspaceTargetProof(
        lexical="a/relative",
        resolved="a/actual name",
        key=physical,
    )
    assert relative_key == physical
    assert open_descriptors() == before
    with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as closed:
        os.fstat(held)
    assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("change", ["name", "resolved", "device", "inode", "owner"])
def test_workspace_target_refuses_mismatched_evidence_and_releases(
    tmp_path: Path, change: str
) -> None:
    root = checkout_path(tmp_path.resolve())
    file = root / "file"
    file.touch()
    native = native_file_key(file)
    key = PhysicalFileKey(
        device=native.device + (change == "device"),
        inode=native.inode + (change == "inode"),
        owner_uid=native.owner_uid + (change == "owner"),
    )
    expected = WorkspaceTargetProof(
        lexical="different" if change == "name" else "file",
        resolved="different" if change == "resolved" else "file",
        key=key,
    )

    with owned_target(root) as owner:
        before = open_descriptors()
        with pytest.raises(WorkspaceTargetError) as refusal:
            owner.prepare("file", expected=expected)

        assert refusal.value.reason is TargetRefusal.BINDING
        assert open_descriptors() == before
        with pytest.raises(WorkspaceTargetError) as consumed:
            owner.prepare("file")
        assert consumed.value.reason is TargetRefusal.CLOSED


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("target", TargetRefusal.BINDING),
        ("link", TargetRefusal.BINDING),
        ("root", TargetRefusal.ROOT),
        ("ancestor", TargetRefusal.ROOT),
        ("size", TargetRefusal.FRESHNESS),
        ("mtime", TargetRefusal.FRESHNESS),
    ],
)
def test_workspace_target_rechecks_root_lineage_binding_and_freshness(
    tmp_path: Path, change: str, reason: TargetRefusal
) -> None:
    parent = tmp_path.resolve()
    outer = parent / "outer"
    root = checkout_path(outer)
    target = root / "file"
    target.write_bytes(b"before")
    alias = root / "alias"
    alias.symlink_to("file")
    original = native_file_key(target)
    original_stamp = target.stat()
    original_root = native_key(root.stat())
    original_outer = native_key(outer.stat())

    with owned_target(root) as owner:
        unheld_count = open_descriptors()
        prepared = owner.prepare("alias")
        if change == "target":
            target.rename(root / "old")
            target.touch()
        elif change == "link":
            alias.rename(root / "old-link")
            alias.symlink_to("./file")
        elif change == "root":
            root.rename(outer / "old")
            checkout_path(outer)
            target.touch()
        elif change == "ancestor":
            saved = parent / "old-outer"
            outer.rename(saved)
            outer.mkdir()
            (saved / root.name).rename(root)
        elif change == "size":
            target.write_bytes(b"after preparation")
        else:
            os.utime(
                target,
                ns=(
                    original_stamp.st_atime_ns,
                    original_stamp.st_mtime_ns + 2_000_000_000,
                ),
            )
        changed = target.stat()
        with pytest.raises(WorkspaceTargetError) as refused:
            owner.revalidate()

        assert open_descriptors() == unheld_count

    assert prepared.key == original
    assert refused.value.reason is reason
    if change in ("ancestor", "link", "size", "mtime"):
        assert native_key(changed) == original
    if change == "target":
        assert native_key(changed) != original
    if change == "size":
        assert changed.st_size != original_stamp.st_size
    if change == "mtime":
        assert changed.st_size == original_stamp.st_size
        assert changed.st_mtime_ns != original_stamp.st_mtime_ns
    if change == "root":
        assert native_key(root.stat()) != original_root
    if change == "ancestor":
        assert native_key(root.stat()) == original_root
        assert native_key(outer.stat()) != original_outer


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/",
        "/not-the-checkout/file",
        "a/",
        "a//b",
        "a/./b",
        "a/../b",
        " file",
        "file ",
        "@file",
        "~file",
        "fi\t le",
        "a\u0085b",
        "a\u00a0b",
        "a\x00b",
        "\ufefffile",
        "a\ud800b",
        "é" * 128,
        "a/" * 16 + "leaf",
        "/".join(["a" * 255] * 5),
    ],
)
def test_workspace_target_refuses_unadmitted_spellings(
    tmp_path: Path, path: str
) -> None:
    root = checkout_path(tmp_path.resolve())

    with owned_target(root) as owner, pytest.raises(WorkspaceTargetError) as refused:
        owner.prepare(path)

    assert refused.value.reason is TargetRefusal.PATH


@pytest.mark.parametrize("character", ["\t", "\u0085", "\u00a0", "\ufeff"])
def test_workspace_target_checks_the_entire_authored_absolute_spelling(
    tmp_path: Path, character: str
) -> None:
    root = checkout_path(tmp_path.resolve() / f"first{character}second")
    path = root / "file"
    path.touch()
    expected = native_file_key(path)

    with owned_target(root) as owner, pytest.raises(WorkspaceTargetError) as refused:
        owner.prepare(str(path))
    with owned_target(root) as owner:
        relative = owner.prepare(path.name)
        actual = native_key(os.fstat(owner.revalidate()))

    assert refused.value.reason is TargetRefusal.PATH
    assert relative.key == actual == expected


def test_workspace_target_rejects_physical_escape_and_nonregular_objects(
    tmp_path: Path,
) -> None:
    parent = tmp_path.resolve()
    root = checkout_path(parent)
    outside = parent / "outside"
    outside.touch()
    (root / "escape").symlink_to("../outside")
    (root / "absolute").symlink_to(outside)
    (root / "cycle").symlink_to("cycle")
    os.link(outside, root / "hard")
    os.mkfifo(root / "fifo")
    (root / "directory").mkdir()
    before = open_descriptors()

    reasons: list[TargetRefusal] = []
    for name in ("escape", "absolute", "cycle", "hard", "fifo", "directory", "missing"):
        with (
            owned_target(root) as owner,
            pytest.raises(WorkspaceTargetError) as refused,
        ):
            owner.prepare(name)
        reasons.append(refused.value.reason)

    assert reasons == [TargetRefusal.PATH] * 6 + [TargetRefusal.SPELLING]
    assert open_descriptors() == before


def test_workspace_target_bounds_symlink_expansion_and_descriptor_ownership(
    tmp_path: Path,
) -> None:
    root = checkout_path(tmp_path.resolve())
    names = tuple(f"d{i}" for i in range(15))
    deepest = root.joinpath(*names)
    deepest.mkdir(parents=True)
    file = deepest / "terminal"
    file.touch()
    for index in range(9):
        (deepest / f"alias{index}").symlink_to(
            "terminal" if index == 8 else f"alias{index + 1}"
        )
    admitted = "/".join((*names, "alias1"))
    refused = "/".join((*names, "alias0"))
    before = open_descriptors()
    observed_max = before

    def measure_descriptors() -> None:
        nonlocal observed_max
        observed_max = max(observed_max, open_descriptors())

    with owned_target(root, check_live=measure_descriptors) as owner:
        anchored_count = open_descriptors()
        target = owner.prepare(admitted)
        prepared_count = open_descriptors()
        descriptor = owner.revalidate()
        revalidated_count = open_descriptors()
    with owned_target(root) as owner, pytest.raises(WorkspaceTargetError) as excess:
        owner.prepare(refused)

    assert target.resolved == "/".join((*names, "terminal"))
    assert target.key == native_file_key(file)
    assert excess.value.reason is TargetRefusal.PATH
    assert prepared_count == anchored_count + 1
    assert revalidated_count == prepared_count
    assert anchored_count < observed_max <= before + 24
    assert open_descriptors() == before
    with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as closed:
        os.fstat(descriptor)
    assert closed.value.errno == errno.EBADF


def test_workspace_target_refuses_at_inherited_cutoff(tmp_path: Path) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "file").touch()
    clock = StepClock()
    cutoff = clock.monotonic_ns() + 100

    with owned_target(root, clock=clock, cutoff=cutoff) as owner:
        before = open_descriptors()
        owner.prepare("file")
        clock.advance(cutoff - clock.monotonic_ns())
        with pytest.raises(WorkspaceTargetError) as refused:
            owner.revalidate()

        assert open_descriptors() == before

    assert clock.monotonic_ns() == cutoff
    assert refused.value.reason is TargetRefusal.DEADLINE


def native_checkout_ancestry(parent: Path, names: tuple[str, ...]) -> Path:
    descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in names:
            os.mkdir(name, mode=0o700, dir_fd=descriptor)
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=descriptor)
            closing, descriptor = descriptor, child
            os.close(closing)
    finally:
        os.close(descriptor)
    return parent.joinpath(*names)


@pytest.mark.parametrize("limit", ["ancestors", "bytes"])
def test_workspace_target_bounds_pwd_before_observing_paths(
    tmp_path: Path, limit: str
) -> None:
    parent = tmp_path.resolve()
    parts = len(parent.parts) - 1
    names = ("d",) * (33 - parts) if limit == "ancestors" else ("d" * 255,) * 16
    root = native_checkout_ancestry(parent, names)
    assert (len(root.parts) - 1 > 32) == (limit == "ancestors")
    assert (len(str(root).encode()) > 4096) == (limit == "bytes")
    clock = StepClock()
    observations: list[int] = []
    checkout = BoundCheckout.capture(root)
    current = open_descriptors()

    try:
        with pytest.raises(WorkspaceTargetError) as refused:
            WorkspaceTarget(
                checkout,
                clock.monotonic_ns() + 100,
                clock,
                check_live=lambda: observations.append(open_descriptors()),
            )
        after = open_descriptors()
    finally:
        checkout.close()

    assert refused.value.reason is TargetRefusal.ROOT
    assert not observations
    assert after == current


def native_names(directory: Path) -> tuple[str, ...]:
    with os.scandir(directory) as entries:
        return tuple(entry.name for entry in entries)


def fill_files(directory: Path, count: int) -> tuple[str, ...]:
    for index in range(count):
        (directory / f"entry-{index:05}").touch()
    return native_names(directory)


def test_workspace_target_bounds_exact_native_visit(tmp_path: Path) -> None:
    root = checkout_path(tmp_path.resolve())
    names = fill_files(root, 4097)
    assert len(names) == 4097
    exact, excess = names[4095:]

    with owned_target(root) as owner:
        proof = owner.prepare(exact)
        confirmed = native_key(os.fstat(owner.revalidate()))
    with owned_target(root) as owner, pytest.raises(WorkspaceTargetError) as refused:
        owner.prepare(excess)

    assert MAX_VISIT_NAMES == 4096
    assert proof.key == confirmed == native_file_key(root / exact)
    assert refused.value.reason is TargetRefusal.CAPACITY


def test_workspace_name_budget_accepts_exact_and_refuses_next_name(
    tmp_path: Path,
) -> None:
    names = fill_files(tmp_path, 4096)
    assert len(names) == 4096
    prefix = (names[4095], names[4095], names[4095], names[4094])
    exact = WorkspaceNameBudget()
    excess = WorkspaceNameBudget()
    before = open_descriptors()

    def check() -> None:
        return None

    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        anchored = open_descriptors()
        for budget in (exact, excess):
            assert all(budget.exact(directory, name, check) for name in prefix)
            assert budget.remaining == 1
            assert open_descriptors() == anchored

        found = exact.exact(directory, names[0], check)
        assert open_descriptors() == anchored
        with pytest.raises(WorkspaceTargetError) as refused:
            excess.exact(directory, names[1], check)
        assert open_descriptors() == anchored
    finally:
        os.close(directory)

    assert MAX_OPERATION_NAMES == 16384
    assert found
    assert exact.remaining == excess.remaining == 0
    assert refused.value.reason is TargetRefusal.CAPACITY
    assert open_descriptors() == before


def aggregate_budget_target(root: Path) -> Path:
    for index in range(4096):
        (root / f"entry-{index:05}").mkdir()
    directories = native_names(root)
    assert len(directories) == 4096
    directory = root / directories[-1]
    files = fill_files(directory, 4096)
    assert len(files) == 4096
    return directory / files[-1]


def test_workspace_target_bounds_two_walks_and_ancestry_together(
    tmp_path: Path,
) -> None:
    root = checkout_path(tmp_path.resolve())
    file = root / "file"
    file.touch()
    excess_root = checkout_path(tmp_path.resolve() / "excess")
    excess = aggregate_budget_target(excess_root)
    charges: list[tuple[int, int]] = []
    before = open_descriptors()

    with owned_target(root, name_charges=charges) as owner:
        root_visits = len(charges)
        proof = owner.prepare(file.name)
        prepare_visits = len(charges)
        descriptor = owner.revalidate()
        confirmed = native_key(os.fstat(descriptor))
    with owned_target(excess_root) as owner:
        anchored = open_descriptors()
        submitted = owner.prepare(excess.relative_to(excess_root).as_posix())
        with pytest.raises(WorkspaceTargetError) as refused:
            owner.revalidate()

        assert open_descriptors() == anchored

    assert root_visits == len(root.parts) - 1
    assert prepare_visits == root_visits + 1
    assert len(charges) == 2 * prepare_visits
    assert charges[0][0] == MAX_OPERATION_NAMES
    costs = [start - end for start, end in charges]
    assert all(cost > 0 for cost in costs)
    assert all(end == start for (_, end), (start, _) in pairwise(charges))
    assert costs[prepare_visits - 1] == costs[-1] == 1
    assert confirmed == proof.key == native_file_key(file)
    assert submitted.key == native_file_key(excess)
    assert refused.value.reason is TargetRefusal.CAPACITY
    assert open_descriptors() == before
    with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as closed:
        os.fstat(descriptor)
    assert closed.value.errno == errno.EBADF


def hdiutil(*args: str, deadline: float | None = None) -> bytes:
    timeout = 30.0 if deadline is None else deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError("APFS image cleanup deadline expired")
    result = subprocess.run(
        ("/usr/bin/hdiutil", *args),
        check=True,
        capture_output=True,
        timeout=timeout,
    )
    return result.stdout


class ApfsEntity(DiskEntity):
    content_hint: StrictStr | None = Field(default=None, alias="content-hint")


class ApfsImage(BaseModel):
    path: StrictStr | None = Field(default=None, alias="image-path")
    entities: tuple[ApfsEntity, ...] = Field(default=(), alias="system-entities")


class ApfsImages(BaseModel):
    images: tuple[ApfsImage, ...] = ()


def attached_image(image: Path, *, deadline: float | None = None) -> ApfsImage | None:
    payload: object = plistlib.loads(hdiutil("info", "-plist", deadline=deadline))
    inventory = ApfsImages.model_validate(payload)
    matches = tuple(
        item
        for item in inventory.images
        if item.path is not None and Path(item.path).resolve() == image
    )
    assert len(matches) <= 1
    return matches[0] if matches else None


def whole_image_device(attachment: ApfsImage) -> str:
    (device,) = (
        entity.device
        for entity in attachment.entities
        if entity.content_hint == "GUID_partition_scheme"
    )
    assert device is not None
    assert re.fullmatch(r"/dev/disk[0-9]{1,8}", device)
    assert stat.S_ISBLK(os.stat(device).st_mode)
    return device


def image_mount_device(attachment: ApfsImage, mount: Path) -> str:
    volumes = tuple(
        entity for entity in attachment.entities if entity.mount_point is not None
    )
    assert len(volumes) == 1, "expected a single APFS mount"
    (volume,) = volumes
    device = volume.device
    assert device is not None
    assert re.fullmatch(r"/dev/disk[0-9]{1,8}s[0-9]{1,4}", device)
    assert volume.mount_point == str(mount), (
        "APFS mount is outside its expected location"
    )
    native = os.stat(device)
    assert stat.S_ISBLK(native.st_mode)
    assert native.st_rdev == mount.stat().st_dev
    return device


def apfs_aliases(directory: Path) -> bool:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if filesystem_kind(descriptor) != "apfs":
            return False
    finally:
        os.close(descriptor)
    spelling = directory / "Kora-Évidence"
    spelling.touch()
    try:
        return native_file_key(spelling) == native_file_key(
            directory / "kora-E\u0301vidence"
        )
    except FileNotFoundError:
        return False
    finally:
        spelling.unlink()


def attach_apfs_volume(image: Path, mount: Path) -> None:
    hdiutil(
        "attach", "-nobrowse", "-owners", "on", "-mountpoint", str(mount), str(image)
    )


def detach_device(device: str, deadline: float) -> None:
    hdiutil("detach", device, deadline=deadline)


def detach_apfs_image(
    image: Path, *, detach: Callable[[str, float], None] = detach_device
) -> None:
    live = attached_image(image)
    if live is None:
        return
    original = image.lstat()
    assert stat.S_ISREG(original.st_mode)
    device = whole_image_device(live)
    deadline = time.monotonic() + 30
    try:
        detach(device, deadline)
    except subprocess.CalledProcessError as failure:
        if failure.returncode != errno.EBUSY:
            raise
        current = attached_image(image, deadline=deadline)
        if (
            current is None
            or current != live
            or not os.path.samestat(original, image.lstat())
            or whole_image_device(current) != device
        ):
            raise
        detach(device, deadline)
    for entity in live.entities:
        if entity.mount_point is not None:
            assert not os.path.ismount(entity.mount_point)


@contextmanager
def owned_apfs_image(parent: Path) -> Generator[tuple[Path, Path]]:
    image = parent / "target.dmg"
    mount = parent / "mount"
    mount.mkdir()
    try:
        hdiutil(
            "create",
            "-size",
            "96m",
            "-layout",
            "GPTSPUD",
            "-fs",
            "APFS",
            "-type",
            "UDIF",
            str(image),
        )
        yield image, mount
    finally:
        detach_apfs_image(image)
        assert attached_image(image) is None
        assert not os.path.ismount(mount)
        image.unlink(missing_ok=True)


@contextmanager
def owned_apfs_volume(parent: Path) -> Generator[Path]:
    with owned_apfs_image(parent) as (image, mount):
        attach_apfs_volume(image, mount)
        live = attached_image(image)
        assert live is not None
        image_mount_device(live, mount)
        assert os.path.ismount(mount)
        assert apfs_aliases(mount)
        yield mount.resolve()


@contextmanager
def native_spelling_workspace(parent: Path, disposable: bool) -> Generator[Path]:
    if disposable or (sys.platform == "darwin" and not apfs_aliases(parent)):
        with owned_apfs_volume(parent) as mount:
            yield checkout_path(mount)
    else:
        yield checkout_path(parent)


if sys.platform == "darwin":

    def test_expired_apfs_cleanup_cannot_start_another_command() -> None:
        deadline = time.monotonic()

        with pytest.raises(TimeoutError, match="APFS image cleanup deadline expired"):
            hdiutil("info", "-plist", deadline=deadline)

    def test_detach_busy_apfs_image_keeps_device_and_deadline(tmp_path: Path) -> None:
        attempts: list[tuple[str, float]] = []

        def transient(device: str, deadline: float) -> None:
            attempts.append((device, deadline))
            if len(attempts) == 1:
                raise subprocess.CalledProcessError(errno.EBUSY, "hdiutil")
            detach_device(device, deadline)

        with owned_apfs_image(tmp_path.resolve()) as (image, mount):
            attach_apfs_volume(image, mount)

            detach_apfs_image(image, detach=transient)

            assert len(attempts) == 2
            assert attempts[0] == attempts[1]
            assert attached_image(image) is None
            assert not os.path.ismount(mount)
        assert not image.exists()

    @pytest.mark.parametrize(
        ("code", "released", "count"),
        [(errno.EBUSY, False, 2), (errno.EIO, False, 1), (errno.EBUSY, True, 1)],
    )
    def test_detach_apfs_image_surfaces_failure(
        tmp_path: Path, code: int, released: bool, count: int
    ) -> None:
        attempts: list[str] = []

        def refused(device: str, deadline: float) -> None:
            attempts.append(device)
            if released:
                detach_device(device, deadline)
            raise subprocess.CalledProcessError(code, "hdiutil")

        with owned_apfs_image(tmp_path.resolve()) as (image, mount):
            attach_apfs_volume(image, mount)

            with pytest.raises(subprocess.CalledProcessError) as failure:
                detach_apfs_image(image, detach=refused)

            assert failure.value.returncode == code
            assert len(attempts) == count
            assert os.path.ismount(mount) is not released
        assert not image.exists()

    @pytest.mark.parametrize("mounted", [False, True])
    def test_workspace_target_releases_whole_apfs_image_after_mount_refusal(
        tmp_path: Path,
        mounted: bool,
    ) -> None:
        parent = tmp_path.resolve()
        failure = "APFS mount is outside" if mounted else "expected a single APFS mount"

        with owned_apfs_image(parent) as (image, mount):
            if mounted:
                attach_apfs_volume(image, mount)
            else:
                hdiutil("attach", "-nomount", "-plist", str(image))
            live = attached_image(image)
            assert live is not None
            assert os.path.ismount(mount) == mounted
            with pytest.raises(AssertionError, match=failure):
                image_mount_device(live, parent / "unaccepted-mount")

        assert attached_image(image) is None
        assert not os.path.ismount(mount)
        assert not image.exists()


@pytest.mark.parametrize(
    "disposable", [False, True] if sys.platform == "darwin" else [False]
)
def test_workspace_target_checks_actual_case_and_unicode_spelling(
    tmp_path: Path,
    disposable: bool,
) -> None:
    with native_spelling_workspace(tmp_path.resolve(), disposable) as root:
        old = root / "target"
        renamed = root / "Target"
        old.touch()
        (root / "café").touch()
        stored = next(
            name
            for name in native_names(root)
            if unicodedata.normalize("NFC", name) == "café"
        )
        normalized = unicodedata.normalize("NFD" if stored == "café" else "NFC", stored)
        old_key = native_file_key(old)
        stored_key = native_file_key(root / stored)

        with owned_target(root) as owner:
            owner.prepare(old.name)
            old.rename(renamed)
            assert old.name not in native_names(root)
            assert renamed.name in native_names(root)
            if sys.platform == "darwin":
                assert native_file_key(old) == native_file_key(renamed) == old_key
            with pytest.raises(WorkspaceTargetError) as case:
                owner.revalidate()
        with owned_target(root) as owner:
            proved = owner.prepare(stored)
            confirmed_key = native_key(os.fstat(owner.revalidate()))
        if sys.platform == "darwin":
            assert normalized != stored
            assert native_file_key(root / normalized) == stored_key
        with (
            owned_target(root) as owner,
            pytest.raises(WorkspaceTargetError) as unicode_alias,
        ):
            owner.prepare(normalized)

        assert native_file_key(renamed) == old_key
        assert case.value.reason is TargetRefusal.SPELLING
        assert proved.lexical == proved.resolved == stored
        assert proved.key == confirmed_key == stored_key
        assert unicode_alias.value.reason is TargetRefusal.SPELLING


@pytest.mark.parametrize("entries", [MAX_VISIT_NAMES - 1, MAX_VISIT_NAMES])
def test_mutation_target_requires_complete_exact_absence_scan(
    tmp_path: Path, entries: int
) -> None:
    root = checkout_path(tmp_path.resolve())
    parent = root / "entries"
    parent.mkdir()
    names = fill_files(parent, entries)
    proof = AbsentMutationProof(
        lexical="entries/absent",
        resolved="entries/absent",
        parent=native_file_key(parent),
        leaf="absent",
    )
    before = open_descriptors()

    with owned_target(root) as owner:
        if entries == MAX_VISIT_NAMES:
            with pytest.raises(WorkspaceTargetError) as refused:
                owner.prepare_mutation(proof.lexical, TargetAccess.WRITE)
            assert refused.value.reason is TargetRefusal.CAPACITY
        else:
            target = owner.prepare_mutation(proof.lexical, TargetAccess.WRITE)
            original = owner.revalidate()
            assert native_key(os.fstat(original)) == proof.parent
            assert target == proof

    assert len(names) == entries
    assert set(native_names(parent)) == set(names)
    assert open_descriptors() == before


def test_mutation_target_holds_and_rechecks_existing_descriptor(
    tmp_path: Path,
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "file"
    leaf.write_bytes(b"old")
    physical = native_file_key(leaf)
    expected = ExistingMutationProof(lexical="file", resolved="file", key=physical)
    before = open_descriptors()

    with owned_target(root) as owner:
        proof = owner.prepare_mutation("file", TargetAccess.EDIT)
        source = owner.edit_source()
        original = os.pread(source, 3, 0)
        retained = owner.revalidate()

    assert proof == expected
    assert retained == source
    assert original == leaf.read_bytes() == b"old"
    assert open_descriptors() == before
    with pytest.raises(OSError, match=os.strerror(errno.EBADF)) as closed:
        os.fstat(retained)
    assert closed.value.errno == errno.EBADF
