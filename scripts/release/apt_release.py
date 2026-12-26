import gzip
import hashlib
import re
import sys
import zlib
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path

STABLE = Path("dists/stable")
RELEASE = STABLE / "Release"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def field(text: str, name: str) -> str:
    values = re.findall(rf"^{name}: (.+)$", text, re.MULTILINE | re.IGNORECASE)
    if len(values) != 1:
        raise ValueError("Missing or duplicate field")
    return values[0]


def release(version: str, date: str) -> bytes:
    if not re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", version):
        raise ValueError("Invalid version")
    body = (
        "Origin: Kora\nLabel: Kora\nSuite: stable\nCodename: stable\n"
        f"Version: {version}\nDate: {date}\n"
        "Architectures: amd64 arm64\nComponents: main\nSHA256:\n"
    )
    expected = {RELEASE}
    for arch in ("amd64", "arm64"):
        package = Path(f"pool/main/k/kora/kora_{version}_{arch}.deb")
        index = STABLE / f"main/binary-{arch}/Packages"
        compressed = index.with_suffix(".gz")
        expected.update((package, index, compressed))
        data = index.read_bytes()
        with gzip.open(compressed) as stream:
            if stream.read(len(data) + 1) != data:
                raise ValueError("Invalid gzip index")
        fields = {
            "Package": "kora",
            "Version": version,
            "Architecture": arch,
            "Filename": str(package),
            "Size": str(package.stat().st_size),
            "SHA256": sha256(package),
        }
        text = data.decode()
        if any(field(text, name) != value for name, value in fields.items()):
            raise ValueError("Package index mismatch")
        for path in (index, compressed):
            body += (
                f" {sha256(path)} {path.stat().st_size} {path.relative_to(STABLE)}\n"
            )
    directories = {parent for path in expected for parent in path.parents}
    if set(Path().rglob("*")) - directories - expected:
        raise ValueError("Unexpected entry in repository")
    return body.encode()


def verified_release() -> bytes:
    for path in Path().rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Invalid repository file")
    data = RELEASE.read_bytes()
    text = data.decode()
    date = parsedate_to_datetime(field(text, "Date"))
    generated = release(
        field(text, "Version"), formatdate(date.timestamp(), usegmt=True)
    )
    if generated != data:
        raise ValueError("Release mismatch")
    return data


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2:
            RELEASE.write_bytes(release(sys.argv[1], formatdate(usegmt=True)))
        else:
            sys.stdout.buffer.write(verified_release())
    except (OSError, ValueError, EOFError, zlib.error):
        sys.exit("Invalid unsigned Kora repository")
