from pathlib import Path

import pytest

from scripts.ci.macos_storage_frontend import (
    STORE_FILES,
    STORE_INDEX,
    VERIFICATION_RECORD,
    Rejected,
    create_payload,
    unpack_payload,
    verified_payload_digest,
)

CASE_OBJECT = f"{STORE_FILES}/12/{'3' * 126}-exec"
IDENTITY = b'{"attempt":"1","checkout":"original"}'


def staged_files(root: Path, names: tuple[str, ...]) -> None:
    for name in names:
        member = root / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_text(name)
        if name == CASE_OBJECT:
            member.chmod(0o755)


def test_storage_payload_only_carries_the_pnpm_offline_inputs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    envelope = tmp_path / "payload.tar.gz"
    expected = (CASE_OBJECT, STORE_INDEX, VERIFICATION_RECORD)
    staged_files(
        source, (*expected, "cache/unrelated-data", "store/v11/projects/value")
    )

    create_payload(source, envelope, IDENTITY)
    unpack_payload(envelope, target, IDENTITY, verified_payload_digest(envelope))

    files = {
        item.relative_to(target).as_posix()
        for item in target.rglob("*")
        if item.is_file()
    }
    assert files == set(expected)
    assert all((target / name).read_text() == name for name in expected)
    assert (target / CASE_OBJECT).stat().st_mode & 0o100


@pytest.mark.parametrize(
    "consumer_identity",
    [
        b'{"attempt":"2","checkout":"original"}',
        b'{"attempt":"1","checkout":"modified"}',
    ],
)
def test_storage_payload_refuses_other_attempt_or_checkout(
    tmp_path: Path, consumer_identity: bytes
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    envelope = tmp_path / "payload.tar.gz"
    staged_files(source, (CASE_OBJECT, STORE_INDEX, VERIFICATION_RECORD))
    create_payload(source, envelope, IDENTITY)
    digest = verified_payload_digest(envelope)

    with pytest.raises(Rejected, match="different inputs or attempt"):
        unpack_payload(envelope, target, consumer_identity, digest)

    assert not list(target.iterdir())


def test_storage_payload_checks_its_digest_before_unpacking(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    envelope = tmp_path / "payload.tar.gz"
    staged_files(source, (CASE_OBJECT, STORE_INDEX, VERIFICATION_RECORD))
    create_payload(source, envelope, IDENTITY)
    original = verified_payload_digest(envelope)
    with envelope.open("ab") as output:
        output.write(b"changed")

    with pytest.raises(Rejected, match="digest mismatch"):
        unpack_payload(envelope, target, IDENTITY, original)

    assert not target.exists()


def test_storage_payload_refuses_a_link_in_the_package_store(tmp_path: Path) -> None:
    source = tmp_path / "source"
    envelope = tmp_path / "payload.tar.gz"
    staged_files(source, (CASE_OBJECT, STORE_INDEX, VERIFICATION_RECORD))
    linked = source / CASE_OBJECT
    linked.unlink()
    linked.symlink_to(source / STORE_INDEX)

    with pytest.raises(Rejected, match="invalid pnpm payload input"):
        create_payload(source, envelope, IDENTITY)
