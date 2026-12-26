import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts.release.version import (
    FIXTURE,
    WEB,
    assets,
    checked_version,
    checksum,
    unpack,
    verify,
)
from tests.support.workflows import step_list, table, workflow_document

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40


def test_native_jobs_cover_the_same_platforms_for_build_and_install() -> None:
    document = workflow_document("packages.yml")
    jobs = table(document["jobs"])
    build = table(jobs["build"])
    install = table(jobs["install"])
    expected = {
        "darwin-arm64": "macos-15",
        "darwin-amd64": "macos-15-intel",
        "linux-arm64": "ubuntu-24.04-arm",
        "linux-amd64": "ubuntu-24.04",
    }

    rows = table(table(build["strategy"])["matrix"])["include"]
    runners = table(table(install["strategy"])["matrix"])["runner"]
    upload = table(step_list(table(jobs["candidate"]))[-1]["with"])

    assert rows == [{"target": key, "runner": value} for key, value in expected.items()]
    assert runners == list(expected.values())
    assert install["needs"] == "build"
    assert table(jobs["candidate"])["needs"] == "install"
    assert upload["name"] == "kora-${{ github.sha }}-${{ github.run_attempt }}"
    assert upload["if-no-files-found"] == "error"
    assert document["permissions"] == {"contents": "read"}


def test_sync_updates_the_fixture_and_console_from_the_locked_version(
    tmp_path: Path,
) -> None:
    previous = checked_version()
    new = "13.20.1"
    for path in WEB, FIXTURE:
        destination = tmp_path / path
        destination.parent.mkdir(parents=True)
        destination.write_bytes((ROOT / path).read_bytes())
    (tmp_path / "uv.lock").write_text(
        f'[[package]]\nname = "kora"\nversion = "{new}"\n'
    )
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{new}"\n')

    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "scripts/release/version.py"),
            "sync",
            previous,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )

    assert result.stdout == new + "\n"
    manifest = json.loads((tmp_path / WEB).read_text())
    assert manifest == {**json.loads(WEB.read_text()), "version": new}
    project = tomllib.loads((tmp_path / FIXTURE).read_text())["project"]
    assert project["dependencies"] == [f"kora=={new}"]


def candidate(archive: Path, version: str) -> None:
    with ZipFile(archive, "x") as zipped:
        zipped.writestr("revision", SHA + "\n")
        zipped.writestr("kora.rb", "Kora")
        zipped.writestr("apt/dists/stable/Release", f"Version: {version}\n")
        for arch in ("amd64", "arm64"):
            base = f"apt/dists/stable/main/binary-{arch}/Packages"
            zipped.writestr(base, arch)
            zipped.writestr(f"{base}.gz", arch)
        manifest = ""
        for name in assets(version):
            content = name.encode()
            zipped.writestr(f"assets/{name}", content)
            manifest += f"{hashlib.sha256(content).hexdigest()}  {name}\n"
        zipped.writestr("assets/SHA256SUMS", manifest)


def test_candidate_restores_the_exact_reviewed_debs(tmp_path: Path) -> None:
    version = checked_version()
    archive = tmp_path / "candidate.zip"
    candidate(archive, version)
    destination = tmp_path / "out"

    unpack(archive, "sha256:" + checksum(archive), destination, SHA)

    files = destination / "assets"
    assert len(list(files.glob("*.tar.gz"))) == 4
    for arch in ("amd64", "arm64"):
        name = f"kora_{version}_{arch}.deb"
        package = destination / "apt/pool/main/k/kora" / name
        assert package.read_bytes() == (files / name).read_bytes() == name.encode()


@pytest.mark.parametrize("problem", ["digest", "revision", "extra"])
def test_candidate_rejects_modified_inputs_before_promotion(
    tmp_path: Path, problem: str
) -> None:
    archive = tmp_path / "candidate.zip"
    version = checked_version()
    candidate(archive, version)
    if problem == "extra":
        with ZipFile(archive, "a") as zipped:
            zipped.writestr("../outside", "untrusted")
    digest = "sha256:" + ("0" * 64 if problem == "digest" else checksum(archive))
    sha = "b" * 40 if problem == "revision" else SHA
    destination = tmp_path / "out"

    with pytest.raises(ValueError, match="candidate"):
        unpack(archive, digest, destination, sha)

    assert not (tmp_path / "outside").exists()


def test_modified_asset_fails_the_manifest_check(tmp_path: Path) -> None:
    version = checked_version()
    archive = tmp_path / "candidate.zip"
    candidate(archive, version)
    destination = tmp_path / "out"
    unpack(archive, "sha256:" + checksum(archive), destination, SHA)
    (destination / "assets" / assets(version)[0]).write_text("modified")

    with pytest.raises(ValueError, match="checksums"):
        verify(destination, SHA, version)
