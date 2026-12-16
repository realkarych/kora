import asyncio
import json
import os
import stat
import sys
import threading
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from kora.ir.json import JsonObject, parse_json_object
from kora.observability import current_diagnostics
from kora.protocols.time import SystemClock
from kora.runner.filesystem import (
    DirectoryAnchor,
    FilesystemError,
    open_ancestry,
    open_private_directory,
    open_private_file,
    require_local_filesystem,
    require_private_acl,
)
from kora.runner.installed_executable import EXECUTABLE_FLAGS, UNTRUSTED_WRITE
from kora.standalone._agent_distribution import prepare_agent_files
from kora.standalone._agent_files import MAX_MANIFEST_SIZE, MAX_PACKAGE_SIZE
from kora.standalone.agent_installation import (
    AgentFiles,
    AgentInstallation,
    InstallationRefused,
    Reason,
)


def selected_runtime() -> tuple[Path, Path]:
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    library = Path(sys.base_prefix) / "lib" / f"libpython{version}.dylib"
    return Path(sys.executable).resolve(strict=True), library.resolve(strict=True)


def _protected_runtime(path: Path) -> None:
    parent, _ = open_ancestry(path.parent, stable_placement=True)
    try:
        with os.fdopen(
            os.open(path.name, EXECUTABLE_FLAGS, dir_fd=parent), "rb"
        ) as stream:
            require_private_acl(stream.fileno())
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in (0, os.getuid())
                or info.st_mode & UNTRUSTED_WRITE
            ):
                raise InstallationRefused(Reason.LOCATION)
    finally:
        os.close(parent)


def _private_file(release: DirectoryAnchor, name: str, limit: int) -> bytes:
    with os.fdopen(open_private_file(release, name, os.O_RDONLY), "rb") as stream:
        require_private_acl(stream.fileno())
        size = os.fstat(stream.fileno()).st_size
        if not 0 < size <= limit:
            raise InstallationRefused(Reason.REFERENCE)
        data = stream.read(size + 1)
        if len(data) != size:
            raise InstallationRefused(Reason.REFERENCE)
        return data


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _pin(document: JsonObject, key: str) -> bytes:
    value = document[key]
    if not isinstance(value, str) or len(value) != 64:
        raise InstallationRefused(Reason.REFERENCE)
    digest = bytes.fromhex(value)
    if digest.hex() != value:
        raise InstallationRefused(Reason.REFERENCE)
    return digest


def prepare_personal_files(
    prefix: Path, interpreter: Path, library: Path
) -> AgentFiles:
    try:
        _protected_runtime(interpreter)
        _protected_runtime(library)
        with (
            closing(DirectoryAnchor.open_path(prefix, stable_placement=True)) as root,
            closing(open_private_directory(root, "kora-release")) as release,
        ):
            require_local_filesystem(release.descriptor)
            require_private_acl(release.descriptor)
            raw = _private_file(release, "manifest.json", MAX_MANIFEST_SIZE)
            wheel = _private_file(release, "kora.whl", MAX_PACKAGE_SIZE)
        document = parse_json_object(json.loads(raw), max_bytes=MAX_MANIFEST_SIZE)
        if (
            set(document)
            != {"members", "wheel_sha256", "interpreter_sha256", "library_sha256"}
            or canonical(document) != raw
        ):
            raise InstallationRefused(Reason.REFERENCE)
        inventory = sha256(
            b"kora.installed-artifacts/1\0" + canonical(document["members"])
        )
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        return prepare_agent_files(
            wheel,
            wheel_sha256=_pin(document, "wheel_sha256"),
            manifest_sha256=inventory.digest(),
            interpreter=str(interpreter),
            interpreter_sha256=_pin(document, "interpreter_sha256"),
            library=str(library),
            library_sha256=_pin(document, "library_sha256"),
            site=str(prefix / "lib" / f"python{version}" / "site-packages"),
            clock=SystemClock(),
            stop=threading.Event(),
        )
    except (OSError, FilesystemError, ValueError, RecursionError):
        raise InstallationRefused(Reason.REFERENCE) from None


def verify_personal_installation() -> None:
    diagnostics = current_diagnostics()
    if diagnostics is None:
        raise InstallationRefused(Reason.UNCHECKED)
    try:
        interpreter, library = selected_runtime()
    except (OSError, RuntimeError):
        raise InstallationRefused(Reason.LOCATION) from None
    files = prepare_personal_files(Path(sys.prefix), interpreter, library)
    if (
        Path(__file__)
        != Path(files.site) / "kora" / "standalone" / "personal_installation.py"
    ):
        raise InstallationRefused(Reason.LOCATION)
    owner = AgentInstallation(SystemClock(), diagnostics)

    async def verify() -> None:
        try:
            await owner.verify(files)
        finally:
            await owner.close()

    asyncio.run(verify())
