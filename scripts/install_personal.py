import sys
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

from kora.standalone._agent_distribution import EXCLUDED
from kora.standalone._agent_files import (
    MAX_MANIFEST_SIZE,
    MAX_MEMBER_SIZE,
    MAX_MEMBERS,
    MAX_NATIVE_SIZE,
    MAX_PACKAGE_SIZE,
)
from kora.standalone.personal_installation import (
    canonical,
    prepare_personal_files,
    selected_runtime,
)


def digest(path: Path, limit: int) -> str:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("Invalid release file size.")
    return sha256(data).hexdigest()


def manifest(wheel: Path, interpreter: Path, library: Path) -> bytes:
    wheel_digest = digest(wheel, MAX_PACKAGE_SIZE)
    members: list[dict[str, object]] = []
    with ZipFile(wheel) as archive:
        entries = archive.infolist()
        if (
            len(entries) > MAX_MEMBERS + len(EXCLUDED)
            or sum(item.file_size for item in entries) > MAX_PACKAGE_SIZE
        ):
            raise ValueError("Invalid wheel inventory.")
        for item in sorted(entries, key=lambda entry: entry.filename):
            if item.file_size > MAX_MEMBER_SIZE:
                raise ValueError("Invalid wheel member size.")
            root, _, suffix = item.filename.partition("/")
            if root.endswith(".dist-info") and suffix in EXCLUDED:
                continue
            members.append(
                {
                    "path": item.filename,
                    "size_bytes": item.file_size,
                    "sha256": sha256(archive.read(item)).hexdigest(),
                }
            )
    data = canonical(
        {
            "members": members,
            "wheel_sha256": wheel_digest,
            "interpreter_sha256": digest(interpreter, MAX_NATIVE_SIZE),
            "library_sha256": digest(library, MAX_NATIVE_SIZE),
        }
    )
    if len(data) > MAX_MANIFEST_SIZE:
        raise ValueError("Invalid release manifest size.")
    return data


def main() -> None:
    prefix = Path(sys.prefix)
    release = prefix / "kora-release"
    interpreter, library = selected_runtime()
    data = manifest(release / "kora.whl", interpreter, library)
    with (release / "manifest.json").open("xb") as target:
        target.write(data)
    prepare_personal_files(prefix, interpreter, library)


if __name__ == "__main__":
    main()
