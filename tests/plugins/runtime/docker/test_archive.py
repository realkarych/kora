import io
import tarfile

import pytest

from kora.plugins.runtime.docker.archive import (
    ArchiveError,
    request_archive,
    work_files,
)

USER = "65534:65533"
SECRET = b"private-candidate-observation"


def member(name: str, content: bytes = SECRET, kind: bytes = tarfile.REGTYPE) -> bytes:
    entry = tarfile.TarInfo(name)
    entry.type = kind
    entry.size = len(content)
    entry.mode = 0o400 if name == "work/request.json" else 0o600
    entry.uid = 65534
    entry.gid = 65533
    return entry.tobuf(tarfile.USTAR_FORMAT) + content + bytes(-len(content) % 512)


ROOT = member("work/", b"", tarfile.DIRTYPE)
RESULT = member("work/result.json")
END = bytes(1024)
ARCHIVE = ROOT + RESULT + END


def test_request_preseeds_private_output_files_for_the_numeric_user() -> None:
    payload = b'{"request":"sealed"}'

    body = request_archive(payload, USER)
    with tarfile.open(mode="r:", fileobj=io.BytesIO(body)) as archive:
        members = archive.getmembers()

    assert [entry.name for entry in members] == [
        "request.json",
        "result.json",
        "stdout",
        "stderr",
    ]
    for output in members[1:]:
        assert output.type == tarfile.REGTYPE
        assert (output.uid, output.gid, output.mode) == (65534, 65533, 0o600)
        assert output.size == 0
    entry = members[0]
    assert entry.name == "request.json"
    assert entry.type == tarfile.REGTYPE
    assert (entry.uid, entry.gid, entry.mode) == (65534, 65533, 0o400)
    assert entry.size == len(payload)
    assert body[entry.offset_data : entry.offset_data + entry.size] == payload


def archive_refusal(body: bytes) -> str:
    with pytest.raises(ArchiveError) as error:
        work_files(body, USER)
    return str(error.value)


def test_refuse_noncanonical_paths() -> None:
    aliases = (
        "/work/result.json",
        "result.json",
        "work/./result.json",
        "work/../result.json",
        "work//result.json",
        "work/result.json/",
        "work/result.json\x00tail",
        "work/RESULT.JSON",
        "work/other",
        "work\\stdout",
    )

    errors = {name: archive_refusal(ROOT + member(name) + END) for name in aliases}

    assert all(name not in message for name, message in errors.items())


def test_refuse_links_devices_and_extended_headers() -> None:
    non_regular = (
        b"1",
        b"2",
        b"3",
        b"4",
        b"5",
        b"6",
        b"7",
        b"x",
        b"g",
        b"L",
        b"K",
        b"S",
        b"\0",
    )

    errors = [
        archive_refusal(ROOT + member("work/stdout", b"", kind) + RESULT + END)
        for kind in non_regular
    ]

    assert all(SECRET.decode() not in message for message in errors)


def test_refuse_missing_or_duplicate_archive_members() -> None:
    bodies = {
        "empty": b"",
        "no-directory": END,
        "zero-root": bytes(512) + RESULT + END,
        "missing-root": RESULT + END,
        "regular-root": member("work", b"") + RESULT + END,
        "duplicate-root": ROOT + ROOT + END,
        "duplicate-file": ROOT + RESULT + RESULT + END,
    }

    errors = {case: archive_refusal(data) for case, data in bodies.items()}

    assert all(SECRET.decode() not in message for message in errors.values())


def test_refuse_invalid_archive_framing() -> None:
    bodies = {
        "early-end": ROOT + bytes(512) + RESULT + END,
        "partial-header": ROOT + RESULT[:511] + END,
        "extra-zero-block": ARCHIVE + bytes(512),
        "short-trailer": ARCHIVE[:-512],
        "truncated": ARCHIVE[:-1],
        "second-archive": ARCHIVE + RESULT + END,
        "misaligned": ARCHIVE + b"\0",
        "nonzero-padding": ROOT + RESULT[:-1] + b"x" + END,
        "bad-checksum": ROOT + RESULT[:148] + b"0000000\0" + RESULT[156:] + END,
    }

    errors = {case: archive_refusal(data) for case, data in bodies.items()}

    assert all(SECRET.decode() not in message for message in errors.values())


def test_refuse_oversized_request_member() -> None:
    body = ROOT + member("work/request.json", bytes(1_048_577)) + END

    message = archive_refusal(body)

    assert SECRET.decode() not in message


@pytest.mark.parametrize("kind", ["link", "mode", "uid", "gid", "size", "root-type"])
def test_refuse_forged_members_even_with_a_valid_header_checksum(kind: str) -> None:
    entry = tarfile.TarInfo("work/stdout")
    entry.uid, entry.gid, entry.mode = 65534, 65533, 0o600
    if kind == "link":
        entry.linkname = "work/request.json"
    elif kind == "uid":
        entry.uid = 0
    elif kind == "gid":
        entry.gid = 0
    elif kind == "mode":
        entry.mode = 0o644
    elif kind == "size":
        entry.size = 1
    if kind == "root-type":
        data = member("work/", b"", tarfile.AREGTYPE) + RESULT + END
    else:
        data = ROOT + entry.tobuf(tarfile.USTAR_FORMAT) + END

    with pytest.raises(ArchiveError) as error:
        work_files(data, USER)

    assert "work/" not in str(error.value)
