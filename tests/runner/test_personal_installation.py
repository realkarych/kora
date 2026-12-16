import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from kora.standalone._agent_files import MAX_MANIFEST_SIZE, InstallationRefused
from kora.standalone.personal_installation import prepare_personal_files
from scripts.install_personal import manifest
from tests.runner.test_agent_distribution import install, payloads, reference, wheel

INSTALLER = Path(__file__).resolve().parents[2] / "scripts" / "install_personal.sh"


def release_files(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    prefix = tmp_path.resolve() / "personal installation"
    release = prefix / "kora-release"
    prefix.mkdir(mode=0o700)
    release.mkdir(mode=0o700)
    interpreter = prefix / "python"
    library = prefix / "libpython.dylib"
    interpreter.write_bytes(b"native")
    library.write_bytes(b"library")
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    site = prefix / "lib" / f"python{version}" / "site-packages"
    files = payloads()
    install(site, files)
    image = release / "kora.whl"
    image.write_bytes(wheel(files))
    image.chmod(0o600)
    inventory = release / "manifest.json"
    inventory.write_bytes(manifest(image, interpreter, library))
    inventory.chmod(0o600)
    return prefix, site, interpreter, library


def test_release_pins_the_wheel_contents_and_runtime(tmp_path: Path) -> None:
    prefix, site, interpreter, library = release_files(tmp_path)
    expected = reference(site, payloads())
    before = set(os.listdir("/dev/fd"))

    actual = prepare_personal_files(prefix, interpreter, library)

    assert actual.members == expected.members
    assert actual.manifest_sha256 == expected.manifest_sha256
    assert actual.interpreter_sha256 == sha256(interpreter.read_bytes()).digest()
    assert actual.library_sha256 == sha256(library.read_bytes()).digest()
    assert set(os.listdir("/dev/fd")) == before


@pytest.mark.parametrize(
    "change",
    [
        "prefix",
        "release",
        "wheel",
        "manifest",
        "library",
        "interpreter",
        "site",
        "content",
        "oversize",
        "invalid",
        "symlink",
        "hardlink",
        "fifo",
    ],
)
def test_release_refuses_changed_files_and_unsafe_placement(
    tmp_path: Path, change: str
) -> None:
    prefix, site, interpreter, library = release_files(tmp_path)
    release = prefix / "kora-release"
    image = release / "kora.whl"
    inventory = release / "manifest.json"
    if change == "prefix":
        prefix.chmod(0o755)
    elif change == "release":
        release.chmod(0o755)
    elif change == "wheel":
        image.write_bytes(image.read_bytes() + b"x")
    elif change == "manifest":
        inventory.chmod(0o640)
    elif change == "library":
        library.chmod(0o666)
    elif change == "interpreter":
        interpreter.chmod(0o777)
    elif change == "site":
        (site / "kora" / "__init__.py").write_bytes(b"substitution")
    elif change == "content":
        inventory.write_bytes(inventory.read_bytes().replace(b"kora/", b"else/"))
    elif change == "oversize":
        inventory.write_bytes(b"x" * (MAX_MANIFEST_SIZE + 1))
    elif change == "invalid":
        inventory.write_bytes(b'{"private":"input"}')
    elif change == "symlink":
        inventory.rename(release / "copy")
        inventory.symlink_to(release / "copy")
    elif change == "hardlink":
        (release / "copy").hardlink_to(image)
    else:
        inventory.unlink()
        os.mkfifo(inventory)
    before = set(os.listdir("/dev/fd"))

    with pytest.raises(InstallationRefused) as refused:
        prepare_personal_files(prefix, interpreter, library)

    assert "private" not in str(refused.value)
    assert str(prefix) not in str(refused.value)
    assert set(os.listdir("/dev/fd")) == before


def test_installer_refuses_existing_prefix_before_running_uv(tmp_path: Path) -> None:
    marker = tmp_path / "existing"
    marker.write_bytes(b"keep")

    result = subprocess.run(
        [INSTALLER, tmp_path],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 1
    assert list(tmp_path.iterdir()) == [marker]
    assert marker.read_bytes() == b"keep"
