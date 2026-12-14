import sys
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest

from kora.conformance.io_helper import (
    RECOVERY_COMPONENT_BYTES,
    HelperError,
    StagedRecoveryRefused,
    read_journal,
    read_staged_header,
    recovery_components,
)
from kora.conformance.journal import (
    STAGED_HEADER_BYTES,
    STAGED_MAGIC,
    StagedRecoveryHeader,
)
from kora.protocols.lifetime import LifetimeReason
from kora.runner.filesystem import DirectoryAnchor


def staged_header() -> StagedRecoveryHeader:
    return StagedRecoveryHeader(
        invocation=bytes.fromhex("a" * 32),
        generation=1,
        revision=42,
        directory=b"d" * 32,
        claim=b"c" * 32,
        scope=b"s" * 32,
        pending=False,
        owners=tuple((pid, b"x" * 32) for pid in range(1, 7)),
    )


def header_record(payload: bytes) -> bytes:
    return (
        STAGED_MAGIC
        + len(payload).to_bytes(2, "big")
        + sha256(payload).digest()
        + payload
    )


def test_staged_recovery_header_leaves_the_full_journal_unread() -> None:
    expected = staged_header()
    payload = expected.encode()
    assert len(payload) == STAGED_HEADER_BYTES
    record = header_record(payload)
    source = BytesIO(record + b"the rest of the journal")

    assert read_staged_header(source) == expected
    assert source.tell() == len(record)


def test_staged_recovery_header_refuses_over_cap_before_body_read() -> None:
    prefix = STAGED_MAGIC + (STAGED_HEADER_BYTES + 1).to_bytes(2, "big")
    source = BytesIO(prefix + b"unread")

    with pytest.raises(StagedRecoveryRefused) as refused:
        read_staged_header(source)

    assert refused.value.reason is LifetimeReason.CAPACITY_EXCEEDED
    assert source.tell() == len(prefix)


def test_staged_recovery_header_refuses_inconsistent_owner_count() -> None:
    payload = staged_header().encode()
    source = BytesIO(header_record(payload[:-1]))

    with pytest.raises(StagedRecoveryRefused) as refused:
        read_staged_header(source)

    assert refused.value.reason is LifetimeReason.JOURNAL_UNAVAILABLE


def test_full_journal_read_never_certifies_preflight_refusal(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "invocation"
    root.mkdir(mode=0o700)
    (root / "journal").write_bytes(STAGED_MAGIC)
    (root / "journal").chmod(0o600)
    directory = DirectoryAnchor.open_path(root)
    try:
        with pytest.raises(HelperError) as raised:
            read_journal(directory)
        assert type(raised.value) is HelperError
        assert raised.value.reason is LifetimeReason.CAPACITY_EXCEEDED
    finally:
        directory.close()


def test_legacy_recovery_header_read_preserves_the_original_position() -> None:
    source = BytesIO(b'{"format":1, "other":"legacy"}')

    assert read_staged_header(source) is None
    assert source.tell() == 0


@pytest.mark.parametrize(
    "prefix",
    [b"XORA-PI\x01", b'{"format":2,', b"KORA-PI", b""],
)
def test_nonlegacy_recovery_cannot_fall_back_to_a_full_read(prefix: bytes) -> None:
    source = BytesIO(prefix + b" " * 100)

    with pytest.raises(HelperError) as refused:
        read_staged_header(source)

    assert refused.value.reason is LifetimeReason.JOURNAL_UNAVAILABLE
    assert source.tell() <= 12


def test_recovery_path_preserves_native_spelling_and_selection() -> None:
    actual = tuple(recovery_components(b"//tmp/./na\xc3\xafve//", b"/state/./other"))
    if sys.platform == "darwin":
        assert actual == (
            b"tmp",
            b"na\xc3\xafve",
            b"Library",
            b"Application Support",
            b"kora",
            b"conformance",
        )
    else:
        assert actual == (b"state", b"other", b"kora", b"conformance")
    assert tuple(recovery_components(b"relative", b"/valid")) == (b"..",)


@pytest.mark.parametrize(
    "invalid",
    [b"/normal/prefix/..", b"/normal/" + b"x" * (RECOVERY_COMPONENT_BYTES + 1)],
)
def test_recovery_path_refuses_before_sending_a_valid_prefix(invalid: bytes) -> None:
    assert tuple(recovery_components(invalid, b"")) == (b"..",)
