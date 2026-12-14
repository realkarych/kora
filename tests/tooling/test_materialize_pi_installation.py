import json
import os
import platform
import socket
import stat
import subprocess
import sys
import zipfile
from hashlib import sha256
from pathlib import Path, PurePosixPath
from struct import pack_into
from typing import Literal

import pytest

from kora.runner.filesystem import open_local_directory
from scripts.ci.pi_sdk_manifest import write_manifest
from scripts.release.materialize_pi_installation import (
    CleanupFailure,
    OutputFailure,
    OutputTree,
    clean_up,
)
from tests.support.observability import ProcessResult, run_python

MODULE = "scripts.release.materialize_pi_installation"
PLATFORM = {
    ("linux", "x86_64"): "linux-x64",
    ("darwin", "arm64"): "darwin-arm64",
}
BRIDGE = "installed/bridge/dist/bridge.js"
NODE = "installed/node"
MARKER = "materializer-private-test-marker"


def prepared(root: Path, bridge: bytes = b"fixture bridge") -> tuple[Path, str]:
    (root / BRIDGE).parent.mkdir(parents=True)
    (root / BRIDGE).write_bytes(bridge)
    (root / NODE).write_bytes(b"fixture node")
    (root / NODE).chmod(0o700)
    (root / "installed/bridge/dist/standard_entry.js").write_bytes(b"fixture entry")
    return root, write_manifest(root)


def pack(
    source: Path, output: Path, *, bad_member: str | None = None
) -> tuple[Path, str]:
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(source.rglob("*")):
            archive.write(path, path.relative_to(source).as_posix())
        if bad_member == "duplicate":
            duplicate = zipfile.ZipInfo("installed/NODE")
            duplicate.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(duplicate, b"alias")
        elif bad_member is not None:
            extra = zipfile.ZipInfo(bad_member)
            kind = stat.S_IFLNK if bad_member == "installed/link" else stat.S_IFREG
            extra.external_attr = (kind | 0o700) << 16
            archive.writestr(extra, MARKER.encode())
    return output, sha256(output.read_bytes()).hexdigest()


def arguments(
    archive: Path,
    parent: Path,
    archive_digest: str,
    manifest_digest: str,
    *,
    target: str | None = None,
) -> list[str]:
    return [
        "-B",
        "-m",
        MODULE,
        "--archive",
        str(archive),
        "--destination-parent",
        str(parent),
        "--archive-sha256",
        archive_digest,
        "--manifest-sha256",
        manifest_digest,
        "--platform",
        target or PLATFORM[sys.platform, platform.machine()],
    ]


def command(
    archive: Path,
    parent: Path,
    archive_digest: str,
    manifest_digest: str,
    *,
    target: str | None = None,
) -> ProcessResult:
    return run_python(
        arguments(archive, parent, archive_digest, manifest_digest, target=target), {}
    )


@pytest.fixture
def destination(tmp_path: Path) -> Path:
    parent = tmp_path.resolve() / "operator-local"
    parent.mkdir(mode=0o700)
    return parent


def refused(result: ProcessResult, parent: Path, reason: str) -> None:
    assert result.code == 1
    assert result.stdout == b""
    assert list(parent.iterdir()) == []
    assert MARKER.encode() not in result.stderr
    records = result.records()
    assert len(records) == 1
    assert records[0]["event"] == "release.pi_materialization.refused"
    assert records[0]["level"] == "WARNING"
    assert records[0]["reason"] == reason


def test_materialize_pi_archive_verifies_and_preserves_bytes(
    tmp_path: Path, destination: Path
) -> None:
    source, manifest = prepared(tmp_path / "prepared")
    archive, digest = pack(source, tmp_path / "transfer.zip")

    result = command(archive, destination, digest, manifest)

    assert result.code == 0
    installed = Path(os.fsdecode(result.stdout.rstrip(b"\n")))
    assert installed.parent == destination
    assert installed.stat().st_ino != source.stat().st_ino
    assert stat.S_IMODE(installed.stat().st_mode) == 0o700
    assert os.access(installed / NODE, os.X_OK)
    for path in source.rglob("*"):
        copied = installed / path.relative_to(source)
        if path.is_file():
            assert copied.read_bytes() == path.read_bytes()
        else:
            assert copied.is_dir()
    assert sha256(archive.read_bytes()).hexdigest() == digest
    assert [record["event"] for record in result.records()] == [
        "release.pi_materialization.completed"
    ]


@pytest.mark.parametrize("corrupted", [False, True])
def test_materialize_pi_archive_refuses_altered_archive(
    tmp_path: Path, destination: Path, corrupted: bool
) -> None:
    source, manifest = prepared(tmp_path / "prepared")
    archive, digest = pack(source, tmp_path / f"{MARKER}.zip")
    if corrupted:
        raw = archive.read_bytes()
        archive.write_bytes(bytes((raw[0] ^ 1,)) + raw[1:])
    else:
        digest = "0" * 64
    unchanged = archive.read_bytes()

    result = command(archive, destination, digest, manifest)

    refused(result, destination, "archive_digest")
    assert archive.read_bytes() == unchanged


def test_materialize_pi_archive_refuses_substituted_inventory(
    tmp_path: Path, destination: Path
) -> None:
    _, original = prepared(tmp_path / "original")
    source, substituted = prepared(tmp_path / "substituted", MARKER.encode())
    archive, digest = pack(source, tmp_path / "transfer.zip")
    assert original != substituted

    result = command(archive, destination, digest, original)

    refused(result, destination, "inventory")


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("../outside", "member"),
        ("installed/link", "member"),
        ("duplicate", "invalid_input"),
        ("miscount", "archive"),
        ("overlimit", "archive"),
        ("local_header", "member"),
    ],
)
def test_materialize_pi_archive_refuses_unsafe_or_oversized_members(
    tmp_path: Path,
    destination: Path,
    case: Literal[
        "../outside",
        "installed/link",
        "duplicate",
        "miscount",
        "overlimit",
        "local_header",
    ],
    reason: str,
) -> None:
    source, manifest = prepared(tmp_path / "original")
    malformed_path = case if "/" in case or case == "duplicate" else None
    archive, _ = pack(source, tmp_path / "transfer.zip", bad_member=malformed_path)
    raw = bytearray(archive.read_bytes())
    match case:
        case "duplicate":
            raw = raw.replace(b"installed/NODE", b"installed/node")
        case "miscount":
            pack_into("<HH", raw, len(raw) - 14, 2, 2)
        case "overlimit":
            pack_into("<I", raw, len(raw) - 10, 32 * 1024 * 1024 + 1)
        case "local_header":
            raw[0] ^= 1
        case "../outside" | "installed/link":
            pass
    archive.write_bytes(raw)
    digest = sha256(raw).hexdigest()

    result = command(archive, destination, digest, manifest)

    refused(result, destination, reason)
    assert not (destination.parent / "outside").exists()
    assert archive.read_bytes() == raw


def test_materialize_pi_archive_refuses_wrong_native_target(
    tmp_path: Path, destination: Path
) -> None:
    source, manifest = prepared(tmp_path / "original")
    archive, digest = pack(source, tmp_path / "transfer.zip")
    wrong = (
        set(PLATFORM.values()) - {PLATFORM[sys.platform, platform.machine()]}
    ).pop()

    result = command(archive, destination, digest, manifest, target=wrong)

    refused(result, destination, "platform")


def test_materializer_argument_refusal_does_not_log_user_input() -> None:
    arguments = ["-B", "-m", MODULE, "--" + MARKER]

    result = run_python(arguments, {})

    assert result.code == 1
    assert result.stdout == b""
    assert MARKER.encode() not in result.stderr
    assert [(record["event"], record["reason"]) for record in result.records()] == [
        ("release.pi_materialization.refused", "arguments")
    ]


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (None, CleanupFailure),
        (BrokenPipeError, BrokenPipeError),
        (OutputFailure, OutputFailure),
    ],
)
def test_materializer_refuses_to_delete_a_replaced_owned_directory(
    destination: Path,
    failure: type[Exception] | None,
    expected: type[Exception],
) -> None:
    root_path = destination / "owned"
    root_path.mkdir(mode=0o700)
    parent = open_local_directory(destination)
    root = open_local_directory(root_path)
    try:
        tree = OutputTree(parent, root)
        path = PurePosixPath("nested")
        tree.add_directory(path, root.descriptor)
        original = root_path / "nested"
        original.rename(root_path / "moved")
        original.mkdir(mode=0o700)
        foreign = original / "foreign"
        foreign.write_text(MARKER)

        with pytest.raises(expected) as refused_cleanup:
            clean_up(tree, None if failure is None else failure())

        assert foreign.read_text() == MARKER
        assert (root_path / "moved").is_dir()
        if failure is OutputFailure:
            assert isinstance(refused_cleanup.value.__cause__, CleanupFailure)
    finally:
        root.close()
        parent.close()


def test_materializer_refuses_readerless_stdout_before_opening_archive(
    tmp_path: Path, destination: Path
) -> None:
    args = arguments(tmp_path / MARKER, destination, "0" * 64, "0" * 64)
    read_end, writer = os.pipe()
    os.close(read_end)

    try:
        result = subprocess.run(
            [sys.executable, *args],
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
    finally:
        os.close(writer)

    assert result.returncode == 1
    assert result.stderr == b""
    assert list(destination.iterdir()) == []


@pytest.mark.parametrize("peer_closed", [True, False])
def test_materializer_refuses_broken_unix_stdout_before_opening_archive(
    tmp_path: Path, destination: Path, peer_closed: bool
) -> None:
    args = arguments(tmp_path / MARKER, destination, "0" * 64, "0" * 64)
    peer, output = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with peer, output:
        if peer_closed:
            peer.close()
        else:
            output.shutdown(socket.SHUT_WR)

        result = subprocess.run(
            [sys.executable, *args],
            stdout=output.fileno(),
            stderr=subprocess.PIPE,
            env={"PATH": os.environ["PATH"], "KORA_LOG_LEVEL": "INFO"},
            timeout=60,
            check=False,
        )

    assert result.returncode == 1
    assert result.stderr == b""
    assert list(destination.iterdir()) == []


def test_materializer_refuses_invalid_logging_configuration() -> None:
    command_line = ["-B", "-m", MODULE]

    result = run_python(command_line, {"KORA_LOG_LEVEL": MARKER})

    assert result.code == 78
    assert result.stdout == b""
    assert result.stderr.startswith(
        b"kora: invalid logging configuration: KORA_LOG_LEVEL: expected one of "
    )
    assert MARKER.encode() not in result.stderr


def test_materializer_refuses_when_stdout_was_closed_before_start(
    tmp_path: Path, destination: Path
) -> None:
    source, manifest = prepared(tmp_path / "prepared")
    archive, digest = pack(source, tmp_path / "transfer.zip")
    args = arguments(archive, destination, digest, manifest)

    result = subprocess.run(
        ["/bin/sh", "-c", 'exec "$0" "$@" 1>&-', sys.executable, *args],
        capture_output=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 1
    assert not result.stdout
    assert not result.stderr
    assert list(destination.iterdir()) == []


def fill_pipe(writer: int) -> None:
    os.set_blocking(writer, False)
    try:
        while True:
            os.write(writer, b"x" * 512)
    except BlockingIOError:
        os.set_blocking(writer, True)


def test_materializer_refuses_a_full_stdout_before_opening_archive(
    tmp_path: Path, destination: Path
) -> None:
    args = arguments(tmp_path / MARKER, destination, "0" * 64, "0" * 64)
    read_end, writer = os.pipe()
    try:
        fill_pipe(writer)

        result = subprocess.run(
            [sys.executable, *args],
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )

        assert_output_failure(result.returncode, result.stderr, destination)
        assert os.get_blocking(writer)
    finally:
        os.close(writer)
        os.close(read_end)


def assert_output_failure(code: int, stderr: bytes, destination: Path) -> None:
    assert code == 70
    records = [json.loads(line) for line in stderr.splitlines()]
    assert len(records) == 1
    assert records[0]["event"] == "process.failed"
    assert records[0]["level"] == "CRITICAL"
    assert records[0]["exit_code"] == 70
    assert MARKER.encode() not in stderr
    assert b"Traceback" not in stderr
    assert list(destination.iterdir()) == []


def test_materializer_refuses_read_only_stdout_before_opening_archive(
    tmp_path: Path, destination: Path
) -> None:
    missing = tmp_path / MARKER
    args = arguments(missing, destination, "0" * 64, "0" * 64)

    with Path(os.devnull).open("rb") as stdout:
        result = subprocess.run(
            [sys.executable, *args],
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )

    assert_output_failure(result.returncode, result.stderr, destination)


def test_materializer_enforces_pipe_buf_before_opening_archive(
    tmp_path: Path, destination: Path
) -> None:
    reader, writer = os.pipe()
    try:
        limit = os.fpathconf(writer, "PC_PIPE_BUF")
        long_directory = destination.joinpath(
            *("a" * 120 for _ in range(limit // 120 + 1))
        )

        result = subprocess.run(
            [
                sys.executable,
                *arguments(tmp_path / MARKER, long_directory, "0" * 64, "0" * 64),
            ],
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
    finally:
        os.close(writer)
        try:
            stdout = os.read(reader, 4096)
        finally:
            os.close(reader)

    assert stdout == b""
    assert_output_failure(result.returncode, result.stderr, destination)


def test_invalid_logging_takes_precedence_over_closed_stdout() -> None:
    args = ["-B", "-m", MODULE]

    result = subprocess.run(
        ["/bin/sh", "-c", 'exec "$0" "$@" 1>&-', sys.executable, *args],
        capture_output=True,
        timeout=60,
        check=False,
        env={**os.environ, "KORA_LOG_LEVEL": MARKER},
    )

    assert result.returncode == 78
    assert result.stdout == b""
    assert result.stderr.startswith(
        b"kora: invalid logging configuration: KORA_LOG_LEVEL: expected one of "
    )
    assert MARKER.encode() not in result.stderr


def test_logging_refusal_exits_when_stderr_is_already_full() -> None:
    read_end, writer = os.pipe()
    try:
        fill_pipe(writer)
        result = subprocess.run(
            ["/bin/sh", "-c", 'exec "$0" -B -m "$1" 1>&-', sys.executable, MODULE],
            stderr=writer,
            timeout=5,
            check=False,
            env={**os.environ, "KORA_LOG_LEVEL": MARKER},
        )

        assert result.returncode == 78
        assert os.get_blocking(writer)
    finally:
        os.close(writer)
        os.close(read_end)
