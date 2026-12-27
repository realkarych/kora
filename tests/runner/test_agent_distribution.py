import io
import json
import os
import stat
import threading
from hashlib import sha256, shake_256
from pathlib import Path
from typing import Final
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from kora.protocols.time import Clock
from kora.standalone._agent_distribution import PREPARATION_NS, prepare_agent_files
from kora.standalone._agent_files import (
    CHUNK_SIZE,
    MAX_MEMBER_SIZE,
    MAX_MEMBERS,
    MAX_NAMES_SIZE,
    MAX_PACKAGE_SIZE,
    AgentFiles,
    InstallationRefused,
    PackageMember,
    Reason,
)
from kora.standalone.agent_installation import release_status
from tests.plugins.runtime.local.frames_support import StepClock

MARKER: Final = b"private-archive-2291"
PACKAGE: Final = (
    "kora/testing/script.py",
    "kora/testing/runner.py",
    "kora/plugins/vcs/git/provider.py",
    "kora/plugins/runtime/local/supervisor.py",
    "kora/plugins/runtime/local/spawn.py",
    "kora/plugins/runtime/local/runtime.py",
    "kora/plugins/harness/fake/adapter.py",
    "kora/__init__.py",
    "kora-1.dist-info/METADATA",
    "kora-1.dist-info/entry_points.txt",
    "kora-1.dist-info/WHEEL",
)
RECORD: Final = "kora-1.dist-info/RECORD"
LICENSE: Final = "kora-1.dist-info/licenses/LICENSE"
NATIVE: Final = sha256(b"native").digest()
LIBRARY: Final = sha256(b"library").digest()


def payloads() -> dict[str, bytes]:
    return {path: MARKER + path.encode() for path in (*PACKAGE, RECORD, LICENSE)}


def wheel(
    files: dict[str, bytes], *, method: int = ZIP_DEFLATED, link: str = ""
) -> bytes:
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        for path, body in files.items():
            entry = ZipInfo(path)
            mode = stat.S_IFREG if path.startswith("kora/") else 0
            if path == link:
                mode = stat.S_IFLNK
            entry.external_attr = (mode | 0o644) << 16
            archive.writestr(entry, body, compress_type=method)
    return stream.getvalue()


def reference(site: Path, files: dict[str, bytes]) -> AgentFiles:
    selected = [
        (name, body)
        for name, body in sorted(files.items())
        if name not in (RECORD, LICENSE)
    ]
    rows = [
        {"path": name, "size_bytes": len(body), "sha256": sha256(body).hexdigest()}
        for name, body in selected
    ]
    manifest = json.dumps(rows, separators=(",", ":"), sort_keys=True).encode()
    return AgentFiles(
        "/external/python",
        NATIVE,
        "/external/library",
        LIBRARY,
        str(site),
        tuple(
            PackageMember(name, len(body), sha256(body).digest())
            for name, body in selected
        ),
        sha256(b"kora.installed-artifacts/1\0" + manifest).digest(),
    )


def install(site: Path, files: dict[str, bytes]) -> None:
    for name, body in files.items():
        if name not in (RECORD, LICENSE):
            target = site / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)


def compare(
    image: bytes,
    expected: AgentFiles,
    *,
    pin: bytes | None = None,
    clock: Clock | None = None,
    stop: threading.Event | None = None,
) -> AgentFiles:
    before = set(os.listdir("/dev/fd"))
    try:
        return prepare_agent_files(
            image,
            wheel_sha256=pin if pin is not None else sha256(image).digest(),
            manifest_sha256=expected.manifest_sha256,
            site=expected.site,
            interpreter=expected.interpreter,
            interpreter_sha256=NATIVE,
            library=expected.library,
            library_sha256=LIBRARY,
            clock=clock or StepClock(),
            stop=stop or threading.Event(),
        )
    finally:
        assert set(os.listdir("/dev/fd")) == before


def refusal(image: bytes, expected: AgentFiles) -> Reason:
    with pytest.raises(InstallationRefused) as failure:
        compare(image, expected)

    assert str(failure.value) == failure.value.reason.value
    return failure.value.reason


@pytest.mark.parametrize("method", [ZIP_STORED, ZIP_DEFLATED])
def test_prepares_all_and_only_matching_members(tmp_path: Path, method: int) -> None:
    files = payloads()
    files["kora/empty"] = b""
    files["kora/sqlite/_native.so"] = shake_256(MARKER).digest(CHUNK_SIZE + 17)
    files["kora/assets/large"] = b"x" * MAX_MEMBER_SIZE
    expected = reference(tmp_path.resolve(), files)
    install(tmp_path, files)

    actual = compare(wheel(files, method=method), expected)

    assert actual == expected
    assert len(expected.members) == len(files) - 2


def test_pins_are_independent_and_checked_before_site(tmp_path: Path) -> None:
    files = payloads()
    expected = reference(tmp_path.resolve() / "absent", files)
    image = wheel(files)
    before_first_member = InterruptClock(4, None)
    files[PACKAGE[0]] = b"substitution"
    changed = wheel(files)

    with pytest.raises(InstallationRefused) as failure:
        compare(image, expected, pin=NATIVE, clock=before_first_member)
    with pytest.raises(InstallationRefused) as expired:
        compare(image, expected, clock=InterruptClock(4, None))
    substitution = refusal(changed, expected)
    missing = refusal(image, expected)

    assert failure.value.reason == Reason.REFERENCE
    assert expired.value.reason == Reason.DEADLINE
    assert substitution == Reason.REFERENCE
    assert missing == Reason.PACKAGE


@pytest.mark.parametrize("name", [PACKAGE[0], PACKAGE[-1], RECORD, LICENSE])
def test_incomplete_archive_refused_with_matching_pins(
    tmp_path: Path, name: str
) -> None:
    files = payloads()
    del files[name]

    reason = refusal(wheel(files), reference(tmp_path.resolve(), files))

    assert reason == Reason.REFERENCE


@pytest.mark.parametrize(
    "name",
    [
        "kora/../escape",
        "kora/testing//other",
        "kora/Testing/script.py",
        "kora/./other",
        "/kora/x",
        "kora\\other",
        "other/entry.py",
        "kora-1.dist-info/unexpected",
        "kora-2.dist-info/METADATA",
        "kora-2.dist-info/RECORD",
        "kora/" + "a" * 252,
    ],
)
def test_invalid_layout_refused_with_matching_pins(tmp_path: Path, name: str) -> None:
    files = payloads()
    files[name] = MARKER

    reason = refusal(wheel(files), reference(tmp_path.resolve(), files))

    assert reason == Reason.REFERENCE


@pytest.mark.parametrize("link", [PACKAGE[0], PACKAGE[-1], LICENSE])
def test_archive_links_cannot_be_read_as_files(tmp_path: Path, link: str) -> None:
    files = payloads()

    reason = refusal(wheel(files, link=link), reference(tmp_path.resolve(), files))

    assert reason == Reason.REFERENCE


@pytest.mark.parametrize(
    "change",
    [
        "duplicate",
        "mismatched",
        "crc",
        "length",
        "compressed",
        "suffix",
        "overlap",
        "truncated",
        "directory",
        "flags",
        "bad_stream",
        "unicode",
    ],
)
def test_malformed_pinned_archive_is_content_free(tmp_path: Path, change: str) -> None:
    files = payloads()
    files["kora/testing/otherx.py"] = files[PACKAGE[0]]
    image = bytearray(wheel(files))
    central = int.from_bytes(image[-6:-2], "little")
    if change == "duplicate":
        image = image.replace(b"kora/testing/otherx.py", PACKAGE[0].encode())
        del files["kora/testing/otherx.py"]
    elif change == "mismatched":
        image[30] ^= 1
    elif change == "suffix":
        image.extend(MARKER)
    elif change == "truncated":
        del image[-1]
    elif change == "directory":
        image[-10:-6] = (2**32 - 1).to_bytes(4, "little")
    elif change == "overlap":
        image[central + 42] = 1
    elif change == "unicode":
        image[30] = image[central + 46] = 255
    elif change == "bad_stream":
        image[30 + len(PACKAGE[0])] = 255
    else:
        offset = {"crc": 14, "length": 22, "compressed": 18, "flags": 6}[change]
        image[offset] ^= 1
        image[central + offset + 2] ^= 1

    reason = refusal(bytes(image), reference(tmp_path.resolve(), files))

    assert reason == Reason.REFERENCE


@pytest.mark.parametrize("limit", ["count", "names", "image", "member", "total"])
def test_wheel_work_is_bounded_before_site(tmp_path: Path, limit: str) -> None:
    files = payloads()
    if limit == "count":
        for index in range(MAX_MEMBERS + 1 - len(PACKAGE)):
            files[f"kora/{index}"] = b""
    elif limit == "names":
        for index in range(600):
            files[f"kora/{index}/" + "z" * 230] = b""
    elif limit == "member":
        files[PACKAGE[0]] = b"x" * (MAX_MEMBER_SIZE + 1)
    elif limit == "total":
        for name in PACKAGE[:4]:
            files[name] = b"x" * MAX_MEMBER_SIZE
    image = wheel(files)
    if limit == "image":
        image = image.ljust(MAX_PACKAGE_SIZE + 1, b"x")

    reason = refusal(image, reference(tmp_path.resolve(), files))

    assert reason == Reason.REFERENCE


def test_deflate_drains_pending_output_at_the_chunk_boundary(tmp_path: Path) -> None:
    literal = "110010000"
    copy_258 = "1100010100000"
    copy_three = "0000001001000"
    bits = "110" + literal * 3 + copy_258 * 254 + copy_three + "0000000"
    compressed = bytes(
        int(bits[start : start + 8][::-1], 2) for start in range(0, len(bits), 8)
    )
    files = payloads()
    last = "kora/final"
    files[last] = b"\x90" * (CHUNK_SIZE + 2)
    image = bytearray(wheel(files))
    directory = int.from_bytes(image[-6:-2], "little")
    central = image.rindex(b"PK\x01\x02")
    local = int.from_bytes(image[central + 42 : central + 46], "little")
    data = local + 30 + len(last)
    size = len(compressed).to_bytes(4, "little")
    image[central + 20 : central + 24] = size
    image[local + 18 : local + 22] = size
    image[-6:-2] = (data + len(compressed)).to_bytes(4, "little")
    image[data:directory] = compressed
    with ZipFile(io.BytesIO(image)) as archive:
        assert archive.read(last) == files[last]
    install(tmp_path, files)
    expected = reference(tmp_path.resolve(), files)

    actual = compare(bytes(image), expected)

    assert actual == expected


def test_stored_length_mismatch_stops_before_payload(tmp_path: Path) -> None:
    files = payloads()
    image = bytearray(wheel(files, method=ZIP_STORED))
    central = int.from_bytes(image[-6:-2], "little")
    image[22:26] = image[central + 24 : central + 28] = bytes(4)
    timer = InterruptClock(5, None)

    with pytest.raises(InstallationRefused) as failure:
        compare(bytes(image), reference(tmp_path.resolve(), files), clock=timer)

    assert failure.value.reason == Reason.REFERENCE


def test_missing_deflate_end_does_not_spin(tmp_path: Path) -> None:
    files = payloads()
    files[PACKAGE[0]] = b""
    image = bytearray(wheel(files, method=ZIP_STORED))
    central = int.from_bytes(image[-6:-2], "little")
    image[8] = image[central + 10] = ZIP_DEFLATED
    timer = InterruptClock(7, None)

    with pytest.raises(InstallationRefused) as failure:
        compare(bytes(image), reference(tmp_path.resolve(), files), clock=timer)

    assert failure.value.reason == Reason.REFERENCE


def test_missing_headers_cannot_expand_the_name_budget(tmp_path: Path) -> None:
    count = MAX_NAMES_SIZE // 256 + 1
    files = {f"kora/{index:04}".ljust(256, "x"): b"" for index in range(count)}
    image = bytearray(wheel(files, method=ZIP_STORED))
    image[-14:-10] = (MAX_MEMBERS + 2).to_bytes(2, "little") * 2
    hashing = (len(image) + CHUNK_SIZE - 1) // CHUNK_SIZE
    timer = InterruptClock(2 + hashing + count + 1, None)

    with pytest.raises(InstallationRefused) as failure:
        compare(bytes(image), reference(tmp_path.resolve(), files), clock=timer)

    assert failure.value.reason == Reason.REFERENCE


def test_unencodable_site_returns_fixed_location_error() -> None:
    files = payloads()
    expected = reference(Path("/private/\ud800"), files)

    reason = refusal(wheel(files), expected)

    assert reason == Reason.LOCATION


@pytest.mark.parametrize("change", ["link", "ancestor", "bytes", "missing"])
def test_installed_mismatch_releases_all_files(tmp_path: Path, change: str) -> None:
    files = payloads()
    expected = reference(tmp_path.resolve(), files)
    install(tmp_path, files)
    target = tmp_path / PACKAGE[0]
    if change == "bytes":
        target.write_bytes(files[PACKAGE[0]][::-1])
    elif change == "missing":
        target.unlink()
    else:
        if change == "ancestor":
            target = target.parent
        target.rename(tmp_path / "copy")
        target.symlink_to(tmp_path / "copy")

    reason = refusal(wheel(files), expected)

    assert reason == Reason.PACKAGE


class InterruptClock(StepClock):
    def __init__(self, step: int, stop: threading.Event | None) -> None:
        super().__init__()
        self.calls = 0
        self.step = step
        self.stop = stop
        self.held = 0

    def monotonic_ns(self) -> int:
        self.calls += 1
        if self.calls == self.step:
            self.held = len(os.listdir("/dev/fd"))
            if self.stop is None:
                self.offset_ns += PREPARATION_NS
            else:
                self.stop.set()
        return super().monotonic_ns()


@pytest.mark.parametrize("stage", ["start", "archive", "file", "settled"])
@pytest.mark.parametrize("reason", [Reason.DEADLINE, Reason.STOPPED])
def test_single_lifetime_includes_final_release(
    tmp_path: Path, stage: str, reason: Reason
) -> None:
    files = payloads()
    expected = reference(tmp_path.resolve(), files)
    install(tmp_path, files)
    image = wheel(files)
    baseline = InterruptClock(0, None)
    initial = compare(image, expected, clock=baseline)
    stop = threading.Event() if reason == Reason.STOPPED else None
    step = {
        "start": 2,
        "archive": 6,
        "file": baseline.calls - 1,
        "settled": baseline.calls,
    }[stage]
    timer = InterruptClock(step - int(stop is not None), stop)
    before = len(os.listdir("/dev/fd"))

    with pytest.raises(InstallationRefused) as failure:
        compare(image, expected, clock=timer, stop=stop)

    assert initial == expected
    assert failure.value.reason == reason
    if stage == "file":
        assert timer.held > before
    if stage == "settled" and stop is None:
        assert timer.held == before


@pytest.mark.parametrize("missing", [None, "personal.py", "personal_stream.py"])
def test_personal_release_requires_both_claude_modules(
    tmp_path: Path, missing: str | None
) -> None:
    files = payloads()
    for path in (
        "kora/plugins/harness/claude/personal.py",
        "kora/plugins/harness/claude/personal_stream.py",
        "kora/plugins/harness/codex/personal.py",
        "kora/plugins/harness/codex/chatgpt.py",
        "kora/plugins/harness/pi/personal.py",
        "kora/plugins/harness/pi/personal_stream.py",
        "kora/ir/agent_workspace.py",
        "kora/plugins/harness/workspace.py",
        "kora/standalone/agent_installation.py",
    ):
        files[path] = path.encode()
    if missing is not None:
        del files["kora/plugins/harness/claude/" + missing]
    site = tmp_path.resolve() / "site"
    install(site, files)

    status = release_status(compare(wheel(files), reference(site, files)))

    assert status == (Reason.VERIFIED if missing is None else Reason.RELEASE)
