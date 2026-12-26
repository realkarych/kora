import hashlib
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path
from zipfile import BadZipFile, ZipFile

WEB = Path("web/package.json")
FIXTURE = Path("tests/fixtures/provider_tooling/project.toml")
STABLE = re.compile(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}")


def checked_version(previous: str | None = None) -> str:
    version: object = tomllib.loads(Path("pyproject.toml").read_text())["project"][
        "version"
    ]
    if not isinstance(version, str) or not STABLE.fullmatch(version):
        raise ValueError("Expected an X.Y.Z project version")
    packages = tomllib.loads(Path("uv.lock").read_text())["package"]
    if [p["version"] for p in packages if p["name"] == "kora"] != [version]:
        raise ValueError("The uv.lock version differs")
    web = WEB.read_text()
    fixture = FIXTURE.read_text()
    expected = previous or version
    if json.loads(web)["version"] != expected or tomllib.loads(fixture)["project"][
        "dependencies"
    ] != [f"kora=={expected}"]:
        raise ValueError("The web or provider fixture version differs")
    if previous is not None:
        if not STABLE.fullmatch(previous):
            raise ValueError("Expected an X.Y.Z previous version")
        WEB.write_text(
            web.replace(f'"version": "{previous}"', f'"version": "{version}"')
        )
        FIXTURE.write_text(fixture.replace(f"kora=={previous}", f"kora=={version}"))
        return checked_version()
    return version


def assets(version: str) -> list[str]:
    return [
        f"kora-{version}-{system}-{arch}.tar.gz"
        for system in ("darwin", "linux")
        for arch in ("amd64", "arm64")
    ] + [f"kora_{version}_{arch}.deb" for arch in ("amd64", "arm64")]


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unpack(archive: Path, digest: str, directory: Path, sha: str) -> None:
    if "sha256:" + checksum(archive) != digest:
        raise ValueError("The candidate archive differs from the reviewed artifact")
    version = checked_version()
    names = {
        "kora.rb",
        "revision",
        "apt/dists/stable/Release",
        "assets/SHA256SUMS",
        *(f"assets/{name}" for name in assets(version)),
        *(
            f"apt/dists/stable/main/binary-{arch}/Packages{suffix}"
            for arch in ("amd64", "arm64")
            for suffix in ("", ".gz")
        ),
    }
    directory.mkdir()
    with ZipFile(archive) as zipped:
        if sorted(zipped.namelist()) != sorted(names):
            raise ValueError("Unexpected candidate files")
        for item in zipped.infolist():
            if not 0 < item.file_size < 100 * 1024**2:
                raise ValueError("Invalid artifact size")
            path = directory / item.filename
            path.parent.mkdir(exist_ok=True, parents=True)
            with zipped.open(item) as source, path.open("xb") as target:
                shutil.copyfileobj(source, target)
    verify(directory, sha, version)
    pool = directory / "apt/pool/main/k/kora"
    pool.mkdir(parents=True)
    for package in (directory / "assets").glob("*.deb"):
        shutil.copyfile(package, pool / package.name)


def verify(directory: Path, sha: str, version: str) -> None:
    if (
        any(path.is_symlink() for path in directory.rglob("*"))
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or (directory / "revision").read_text() != sha + "\n"
    ):
        raise ValueError("Unexpected candidate revision or symlink")
    files = directory / "assets"
    names = assets(version)
    if {file.name for file in files.iterdir()} != {*names, "SHA256SUMS"}:
        raise ValueError("Unexpected release inventory")
    manifest = ""
    for name in names:
        file = files / name
        if not file.is_file() or not 0 < file.stat().st_size < 100 * 1024**2:
            raise ValueError(f"Missing or oversized asset {name}")
        manifest += f"{checksum(file)}  {name}\n"
    if (files / "SHA256SUMS").read_bytes() != manifest.encode("ascii"):
        raise ValueError("Incorrect release checksums")
    if (
        f"Version: {version}\n"
        not in (directory / "apt/dists/stable/Release").read_text().split("SHA256:")[0]
    ):
        raise ValueError("Incorrect APT release version")


if __name__ == "__main__":
    try:
        match sys.argv[1:]:
            case ["check"]:
                sys.stdout.write(checked_version() + "\n")
            case ["sync", previous]:
                sys.stdout.write(checked_version(previous) + "\n")
            case ["verify", directory, revision]:
                verify(Path(directory), revision, checked_version())
            case ["unpack", archive, digest, directory, revision]:
                unpack(Path(archive), digest, Path(directory), revision)
            case _:
                sys.exit("Expected check, sync, verify or unpack")
    except (ValueError, KeyError, TypeError, OSError, BadZipFile) as error:
        sys.exit(str(error))
