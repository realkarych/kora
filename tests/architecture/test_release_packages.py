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
    tag_version,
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
    assert build["needs"] == "source"
    assert install["needs"] == ["source", "build"]
    assert install["if"] == "github.event_name != 'release'"
    assert table(jobs["candidate"])["needs"] == ["source", "build", "install"]
    assert table(jobs["candidate"])["if"] == (
        "${{ !cancelled() && needs.build.result == 'success' && "
        "(needs.install.result == 'success' || (github.event_name == 'release' && "
        "needs.install.result == 'skipped')) }}"
    )
    assert upload["name"] == "${{ needs.source.outputs.artifact }}"
    assert upload["if-no-files-found"] == "error"
    assert document["permissions"] == {"contents": "read"}
    assert all("permissions" not in table(job) for job in jobs.values())
    assert all("environment" not in table(job) for job in jobs.values())


@pytest.mark.parametrize("tag", ["v0.1.0", "v0.1.1", "v0.2.0", "v1.0.0", "v42.10.53"])
def test_release_version_comes_from_the_github_tag(tag: str) -> None:
    version = tag_version(tag)

    assert version == tag[1:]


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "1.2.3",
        "V1.2.3",
        "v1.2",
        "v01.2.3",
        "v1.02.3",
        "v1.2.03",
        "v1.2.3-rc1",
        "v1.2.3+build",
        "v1.1000000000.3",
        "v1.2.3\nextra=true",
        "v1.2.3/../archive",
    ],
)
def test_only_tags_understood_by_the_upgrade_client_are_accepted(tag: str) -> None:
    with pytest.raises(ValueError, match="release tag"):
        tag_version(tag)


def test_sync_updates_the_fixture_and_console_from_the_locked_version(
    tmp_path: Path,
) -> None:
    previous = checked_version()
    new = "13.20.1"
    for path in WEB, FIXTURE:
        destination = tmp_path / path
        destination.parent.mkdir(parents=True)
        destination.write_bytes((ROOT / path).read_bytes())
    original = tmp_path / "original.lock"
    locked = f'[[package]]\nname = "kora"\nversion = "{previous}"\n'
    original.write_text(locked)
    (tmp_path / "uv.lock").write_text(locked.replace(previous, new))
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{new}"\n')

    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "scripts/release/version.py"),
            "sync",
            previous,
            f"v{new}",
            str(original),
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


def test_stamping_the_tag_cannot_change_a_locked_dependency(tmp_path: Path) -> None:
    original = tmp_path / "original.lock"
    original.write_text(
        '[[package]]\nname = "kora"\nversion = "0.1.0"\n'
        '[[package]]\nname = "dependency"\nversion = "0.1.0"\n'
    )
    changed = original.read_text().replace("0.1.0", "2.0.0")
    (tmp_path / "uv.lock").write_text(changed)

    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "scripts/release/version.py"),
            "sync",
            "0.1.0",
            "v2.0.0",
            str(original),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode != 0
    assert "Only Kora's own version" in result.stderr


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
    version = "24.11.9"
    archive = tmp_path / "candidate.zip"
    candidate(archive, version)
    destination = tmp_path / "out"

    unpack(archive, "sha256:" + checksum(archive), destination, SHA, version)

    files = destination / "assets"
    assert len(list(files.glob("*.tar.gz"))) == 4
    for arch in ("amd64", "arm64"):
        name = f"kora_{version}_{arch}.deb"
        package = destination / "apt/pool/main/k/kora" / name
        assert package.read_bytes() == (files / name).read_bytes() == name.encode()


@pytest.mark.parametrize("problem", ["digest", "revision", "extra", "version"])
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
    expected = "24.11.9" if problem == "version" else version
    destination = tmp_path / "out"

    with pytest.raises(ValueError, match="candidate"):
        unpack(archive, digest, destination, sha, expected)

    assert not (tmp_path / "outside").exists()


def test_modified_asset_fails_the_manifest_check(tmp_path: Path) -> None:
    version = checked_version()
    archive = tmp_path / "candidate.zip"
    candidate(archive, version)
    destination = tmp_path / "out"
    unpack(archive, "sha256:" + checksum(archive), destination, SHA, version)
    (destination / "assets" / assets(version)[0]).write_text("modified")

    with pytest.raises(ValueError, match="checksums"):
        verify(destination, SHA, version)
