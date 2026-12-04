from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
from collections.abc import Iterator, Sequence
from pathlib import Path

INPUTS = (".node-version", "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml")
MANIFEST = "manifest.json"
PAYLOAD = "frontend.tar.gz"
VERIFICATION_RECORD = "cache/lockfile-verified.jsonl"
STORE_INDEX = "store/v11/index.db"
STORE_FILES = "store/v11/files"
STORE_OBJECT = re.compile(rf"{STORE_FILES}/[0-9a-f]{{2}}/[0-9a-f]{{126}}(?:-exec)?")
REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
POSITIVE_INTEGER = re.compile(r"[1-9][0-9]*")
MAX_PAYLOAD_BYTES = 256 * 1024**2
MAX_EXPANDED_BYTES = 1024**3
MAX_MEMBERS = 65_536


class Rejected(ValueError):
    pass


def workflow_value(name: str, pattern: re.Pattern[str]) -> str:
    value = os.environ[name]
    if not pattern.fullmatch(value):
        raise Rejected("invalid workflow identity")
    return value


def manifest() -> bytes:
    revision = workflow_value("GITHUB_SHA", REVISION)
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise Rejected("wrong frontend host platform")
    frontend = {name: Path("web", name).read_bytes() for name in INPUTS}
    node = frontend[".node-version"].decode().strip()
    pnpm = os.environ["KORA_FRONTEND_PNPM"]
    if (
        os.environ["KORA_FRONTEND_NODE"] != f"v{node}"
        or json.loads(frontend["package.json"]).get("packageManager") != f"pnpm@{pnpm}"
    ):
        raise Rejected("unexpected frontend tool versions")
    identity = {
        "run": workflow_value("GITHUB_RUN_ID", POSITIVE_INTEGER),
        "attempt": workflow_value("GITHUB_RUN_ATTEMPT", POSITIVE_INTEGER),
        "checkout": revision,
        "requested": workflow_value("KORA_REQUESTED_REVISION", REVISION),
        "platform": "macos-15-arm64",
        "node": node,
        "pnpm": pnpm,
        "inputs": {
            name: hashlib.sha256(content).hexdigest()
            for name, content in frontend.items()
        },
    }
    return json.dumps(identity, sort_keys=True).encode()


def source_members(root: Path) -> Iterator[Path]:
    yield root / VERIFICATION_RECORD
    index = root / STORE_INDEX
    if any(
        index.with_name(f"{index.name}{suffix}").exists()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise Rejected("pnpm package index is still open")
    yield index
    for shard in sorted((root / STORE_FILES).iterdir()):
        if shard.is_symlink() or not shard.is_dir():
            raise Rejected("invalid pnpm store shard")
        yield from sorted(shard.iterdir())


def permitted_member(name: str) -> bool:
    return name in {VERIFICATION_RECORD, STORE_INDEX} or bool(
        STORE_OBJECT.fullmatch(name)
    )


def create_payload(root: Path, destination: Path, identity: bytes) -> None:
    with tarfile.open(
        destination, mode="x:gz", format=tarfile.GNU_FORMAT, compresslevel=1
    ) as archive:
        header = tarfile.TarInfo(MANIFEST)
        header.size = len(identity)
        archive.addfile(header, io.BytesIO(identity))
        for path in source_members(root):
            name = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if not permitted_member(name) or not stat.S_ISREG(mode):
                raise Rejected("invalid pnpm payload input")
            header = archive.gettarinfo(str(path), name)
            header.uid = header.gid = 0
            header.uname = header.gname = ""
            header.mode = 0o755 if mode & stat.S_IXUSR else 0o644
            with path.open("rb") as source:
                archive.addfile(header, source)


def verified_payload_digest(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_PAYLOAD_BYTES:
        raise Rejected("invalid frontend payload file")
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def unpack_payload(
    payload: Path, root: Path, identity: bytes, expected_digest: str
) -> None:
    if verified_payload_digest(payload) != expected_digest:
        raise Rejected("frontend payload digest mismatch")
    root.mkdir(mode=0o700)
    with tarfile.open(payload, mode="r|gz") as archive:
        header = archive.next()
        if (
            header is None
            or header.name != MANIFEST
            or not header.isfile()
            or header.size != len(identity)
        ):
            raise Rejected("invalid frontend payload manifest")
        manifest_data = archive.extractfile(header)
        if manifest_data is None or manifest_data.read() != identity:
            raise Rejected("frontend payload belongs to different inputs or attempt")
        total = 0
        count = 0
        while (member := archive.next()) is not None:
            count += 1
            total += member.size
            if (
                count > MAX_MEMBERS
                or total > MAX_EXPANDED_BYTES
                or member.size < 0
                or not member.isfile()
                or not permitted_member(member.name)
            ):
                raise Rejected("invalid frontend payload member")
            source = archive.extractfile(member)
            if source is None:
                raise Rejected("missing frontend payload member")
            destination = root / member.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with source, destination.open("xb") as output:
                shutil.copyfileobj(source, output)
            if member.name.endswith("-exec"):
                destination.chmod(0o755)
    if (
        not all(
            (root / name).is_file() and (root / name).stat().st_size > 0
            for name in (VERIFICATION_RECORD, STORE_INDEX)
        )
        or not (root / STORE_FILES).is_dir()
    ):
        raise Rejected("incomplete frontend payload")


def prepare(location: Path) -> None:
    payload = location / PAYLOAD
    create_payload(location / "prepared", payload, manifest())
    digest = verified_payload_digest(payload)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        stream.write(f"payload_sha256={digest}\n")
    sys.stdout.write(
        f"Prepared macOS storage frontend payload: {payload.stat().st_size} bytes\n"
    )


def consume(payload: Path, destination: Path) -> None:
    digest = workflow_value("KORA_FRONTEND_PAYLOAD_SHA256", DIGEST)
    unpack_payload(payload, destination, manifest(), digest)


def main(arguments: Sequence[str]) -> int:
    match arguments:
        case ["prepare", location]:
            prepare(Path(location))
        case ["consume", payload, destination]:
            consume(Path(payload), Path(destination))
        case _:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
