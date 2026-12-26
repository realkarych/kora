import gzip
import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

CHECK = Path(__file__).resolve().parents[2] / "scripts/release/apt_release.py"
STABLE = Path("dists/stable")
INDEX = STABLE / "main/binary-arm64/Packages"


def write_apt_repository(root: Path) -> bytes:
    stable = root / STABLE
    pool = root / "pool/main/k/kora"
    pool.mkdir(parents=True)
    release = (
        "Origin: Kora\nLabel: Kora\nSuite: stable\nCodename: stable\n"
        "Version: 1.2.3\nDate: Thu, 01 Jan 2026 00:00:00 GMT\n"
        "Architectures: amd64 arm64\nComponents: main\nSHA256:\n"
    )
    for arch in ("amd64", "arm64"):
        package = pool / f"kora_1.2.3_{arch}.deb"
        payload = arch.encode()
        package.write_bytes(payload)
        index = stable / f"main/binary-{arch}/Packages"
        index.parent.mkdir(parents=True)
        data = (
            f"Package: kora\nVersion: 1.2.3\nArchitecture: {arch}\n"
            f"Filename: {package.relative_to(root)}\nSize: {len(payload)}\n"
            f"SHA256: {hashlib.sha256(payload).hexdigest()}\n\n"
        ).encode()
        compressed = gzip.compress(data, mtime=0)
        for filename, content in (
            (index, data),
            (index.with_suffix(".gz"), compressed),
        ):
            filename.write_bytes(content)
            digest = hashlib.sha256(content).hexdigest()
            release += f" {digest} {len(content)} {filename.relative_to(stable)}\n"
    (stable / "Release").write_bytes(release.encode())
    return release.encode()


def verify(directory: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK)],
        cwd=directory,
        capture_output=True,
        check=False,
        timeout=10,
    )


def test_pages_reproduces_exact_apt_release_bytes(tmp_path: Path) -> None:
    expected = write_apt_repository(tmp_path)

    result = verify(tmp_path)

    assert result.returncode == 0
    assert result.stdout == expected
    assert result.stderr == b""


@pytest.mark.parametrize(
    "entry",
    [
        Path("pool/main/k/kora/kora_1.2.3_amd64.deb"),
        Path("pool/main/k/kora/kora_1.2.3_arm64.deb"),
        STABLE / "Release",
        INDEX,
        INDEX.with_suffix(".gz"),
        Path("other.html"),
    ],
)
def test_pages_refuses_changed_or_extra_apt_files(tmp_path: Path, entry: Path) -> None:
    write_apt_repository(tmp_path)
    (tmp_path / entry).write_bytes(b"other")

    result = verify(tmp_path)

    assert result.returncode != 0
    assert result.stdout == b""


def test_pages_refuses_a_link_to_an_otherwise_correct_index(tmp_path: Path) -> None:
    site = tmp_path / "site"
    write_apt_repository(site)
    index = site / INDEX
    target = index.rename(tmp_path / "copy")
    index.symlink_to(target)

    result = verify(site)

    assert result.returncode != 0
    assert result.stdout == b""
