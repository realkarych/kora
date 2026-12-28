import errno
import fcntl
import os
import socket
import stat
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from kora.client.transport import TOKEN
from kora.ir.agent_workspace import PersonalHarness
from kora.models.console import is_loopback_http_origin
from kora.protocols.identity_records import Pid, ProcessIdentity

STATE_VARIABLE = "KORA_STATE_DIR"
RUNTIME = "runtime.json"
LOG = "service.log"
CREDENTIALS = "credentials"
DATA = ".kora-data"
PRIVATE_LIMIT = 4096
MANAGED = "KORA_PERSONAL_MANAGED"
PRIMARY = "KORA_PERSONAL_PRIMARY"
MANAGED_BINDING = "KORA_PERSONAL_BINDING"
REPOSITORIES = "KORA_REPOSITORIES"
LEGACY_REPOSITORIES = "KORA_PERSONAL_CODING"


def repository_settings(environment: Mapping[str, str]) -> str | None:
    return environment.get(REPOSITORIES, environment.get(LEGACY_REPOSITORIES))


class UnsafeState(ValueError):
    pass


class PersonalStartupRefusal(StrEnum):
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    EXECUTABLE_RELATIVE = "executable_relative"
    EXECUTABLE_SYMLINK = "executable_symlink"
    EXECUTABLE_MISSING = "executable_missing"
    EXECUTABLE_NOT_FILE = "executable_not_file"
    EXECUTABLE_EMPTY = "executable_empty"
    EXECUTABLE_PERMISSION_DENIED = "executable_permission_denied"
    BINARY_MISMATCH = "binary_mismatch"
    CODING_CONFIGURATION = "coding_configuration"
    REPOSITORY_NAME = "repository_name"
    REPOSITORY_PATH = "repository_path"
    WORKTREES_DIRECTORY = "worktrees_directory"
    CODEX_HOST = "codex_host"
    CLAUDE_MCP = "claude_mcp"
    PI_MCP = "pi_mcp"
    INSTALLATION_REFUSED = "installation_refused"
    DATABASE_UPGRADE_REQUIRED = "database_upgrade_required"
    STATE_PREPARATION_FAILED = "state_preparation_failed"
    STATE_FILESYSTEM_ERROR = "state_filesystem_error"
    STATE_LOCKED = "state_locked"
    CREDENTIAL_OUTPUT_REQUIRED = "credential_output_required"
    GROUP_LEADER_REQUIRED = "group_leader_required"
    OS_ERROR = "os_error"


AGENT_HINTS = {
    PersonalStartupRefusal.REPOSITORY_NAME: (
        "Check the project name in KORA_REPOSITORIES. Use a unique name of 1 to "
        "64 ASCII letters, digits, dots, underscores or hyphens starting with a "
        "letter or digit. The name local is reserved. For a folder with spaces, "
        "use a JSON map with a short alias as the key."
    ),
    PersonalStartupRefusal.REPOSITORY_PATH: (
        "Check the path in KORA_REPOSITORIES. Use an existing Git checkout root "
        "with a commit. For JSON, use the absolute path without symlinks."
    ),
    PersonalStartupRefusal.WORKTREES_DIRECTORY: (
        "Check KORA_WORKTREES_DIR or the default worktrees directory. Use an "
        "absolute path outside the checkout without symlinks. Use a directory "
        "you own without group or other write access."
    ),
    PersonalStartupRefusal.CODING_CONFIGURATION: (
        "Check KORA_REPOSITORIES and KORA_WORKTREES_DIR. Use trusted Git paths "
        "separated by commas or "
        "colons, or a JSON map of project names to absolute Git paths, "
        "full revisions and optional mcp permissions."
    ),
    PersonalStartupRefusal.CODEX_HOST: (
        "An older service requested codex-code-mode-host. Update Kora or "
        "use kora install-agent codex on Apple silicon."
    ),
    PersonalStartupRefusal.CLAUDE_MCP: (
        "Native Claude MCP requires a regular file you own. "
        "Check ~/.claude/mcp.json for group or other write access."
    ),
    PersonalStartupRefusal.PI_MCP: (
        "Native Pi MCP requires a regular file you own. "
        "Check ~/.pi/agent/mcp.json for group or other write access."
    ),
}


def supported_platform() -> bool:
    return sys.platform in {"darwin", "linux"}


def classify_executable_error(error: OSError) -> PersonalStartupRefusal:
    """Map an executable inspection OS error to a bounded startup refusal code."""
    if error.errno == errno.ELOOP:
        return PersonalStartupRefusal.EXECUTABLE_SYMLINK
    if error.errno in {errno.ENOENT, errno.ENOTDIR}:
        return PersonalStartupRefusal.EXECUTABLE_MISSING
    if error.errno in {errno.EACCES, errno.EPERM}:
        return PersonalStartupRefusal.EXECUTABLE_PERMISSION_DENIED
    return PersonalStartupRefusal.OS_ERROR


def executable_refusal(executable: Path | str) -> PersonalStartupRefusal | None:
    """Return a bounded refusal code when the personal executable path is unsuitable."""
    if not os.path.isabs(executable):
        return PersonalStartupRefusal.EXECUTABLE_RELATIVE
    try:
        info = os.stat(executable)
    except OSError as error:
        return classify_executable_error(error)
    if not stat.S_ISREG(info.st_mode):
        return PersonalStartupRefusal.EXECUTABLE_NOT_FILE
    if not os.access(executable, os.X_OK):
        return PersonalStartupRefusal.EXECUTABLE_PERMISSION_DENIED
    if info.st_size == 0:
        return PersonalStartupRefusal.EXECUTABLE_EMPTY
    return None


@dataclass(frozen=True, slots=True)
class PersonalSecurity:
    check_storage: Callable[[int], None]
    identify: Callable[[int], ProcessIdentity | None]
    attest: Callable[[socket.socket], ProcessIdentity]


_SECURITY: ContextVar[PersonalSecurity] = ContextVar("personal_security")


@contextmanager
def personal_security(security: PersonalSecurity) -> Generator[None, None, None]:
    token = _SECURITY.set(security)
    try:
        yield
    finally:
        _SECURITY.reset(token)


def security() -> PersonalSecurity:
    try:
        return _SECURITY.get()
    except LookupError:
        raise ValueError("Personal verification unavailable") from None


def control_directory(identity: ProcessIdentity) -> Path:
    base = Path("/", "private", "tmp") if sys.platform == "darwin" else Path("/", "tmp")
    info = base.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or not info.st_mode & stat.S_ISVTX
    ):
        raise ValueError("Unsafe system temporary directory")
    return base / f"kora-{os.getuid()}-{identity.pid}-{identity.start_time}"


def binding(root: int, data: int, log: int) -> bytes:
    return b"".join(
        value.to_bytes(8, "big")
        for fd in (root, data, log)
        for value in (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
    )


class PersonalRuntime(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True
    )

    url: str
    namespace: Literal["default"] = "default"
    harness: PersonalHarness = "codex"
    pid: Pid
    pgid: Pid
    identity: ProcessIdentity

    @model_validator(mode="after")
    def check_service(self) -> Self:
        if (
            not is_loopback_http_origin(self.url)
            or self.pid <= 1
            or self.pid != self.pgid
            or self.identity.pid != self.pid
            or not self.identity.leads_group
        ):
            raise ValueError("Invalid personal service metadata")
        return self


def personal_directory(environment: Mapping[str, str]) -> Path:
    selected = environment.get(STATE_VARIABLE)
    if selected is None:
        home = environment.get("HOME")
        if not home or not Path(home).is_absolute():
            raise ValueError("Missing HOME")
        return Path(home) / ".local/share/kora/personal"
    if not selected:
        raise ValueError("Missing state directory")
    return Path(selected).absolute()


@contextmanager
def private_descriptor(
    path: Path | str,
    *,
    parent: int | None = None,
    directory: bool = False,
    flags: int = os.O_RDONLY,
) -> Generator[int, None, None]:
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(
        path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=parent
    )
    try:
        security().check_storage(fd)
        info = os.fstat(fd)
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
            or (
                not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
            )
        ):
            raise UnsafeState("Unsafe personal state")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def state_root(directory: Path, *, create: bool = False) -> Generator[int, None, None]:
    if not directory.is_absolute() or ".." in directory.parts or not directory.name:
        raise ValueError("Invalid personal directory")
    directory = directory.parent.resolve() / directory.name
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open("/", flags)
    try:
        for component in directory.parts[1:]:
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            child = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = child
            security().check_storage(parent)
            if os.fstat(parent).st_uid not in (0, os.getuid()):
                raise UnsafeState("Unsafe personal directory owner")
        with private_descriptor(".", parent=parent, directory=True) as root:
            yield root
    finally:
        os.close(parent)


def private_bytes(root: int, name: str) -> bytes:
    with private_descriptor(name, parent=root) as fd:
        data = os.read(fd, PRIVATE_LIMIT + 1)
        if not data or len(data) > PRIVATE_LIMIT:
            raise ValueError("Invalid private file")
        return data


def personal_token(root: int) -> str:
    lines = private_bytes(root, CREDENTIALS).decode("ascii").splitlines()
    if len(lines) != 2:
        raise ValueError("Invalid personal credentials")
    cli, _, token = lines[0].partition("=")
    mcp, _, other = lines[1].partition("=")
    if (
        cli != "KORA_TOKEN"
        or mcp != "KORA_MCP_TOKEN"
        or not TOKEN.fullmatch(token)
        or not TOKEN.fullmatch(other)
        or token == other
    ):
        raise ValueError("Invalid personal credentials")
    return token


def read_runtime(root: int) -> PersonalRuntime:
    return PersonalRuntime.model_validate_json(private_bytes(root, RUNTIME))


def state_locked(root: int, name: str = DATA) -> bool:
    with private_descriptor(name, parent=root, directory=name == DATA) as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def verify_service(root: int, service: PersonalRuntime, *, stop: bool = False) -> None:
    checks = security()
    if (
        checks.identify(service.pid) != service.identity
        or not state_locked(root)
        or not state_locked(root, LOG)
    ):
        raise ValueError("Stale personal service")
    directory = control_directory(service.identity)
    with (
        private_descriptor(DATA, parent=root, directory=True) as data,
        private_descriptor(LOG, parent=root) as log,
        private_descriptor(directory, directory=True),
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control,
    ):
        control.settimeout(1)
        control.connect(str(directory / "control"))
        if checks.attest(control) != service.identity:
            raise ValueError("Unverified personal service")
        address = int(service.url.rsplit(":", 1)[1]).to_bytes(2, "big")
        control.sendall(binding(root, data, log) + address)
        if control.recv(1) != b"+" or checks.identify(service.pid) != service.identity:
            raise ValueError("Personal service changed")
        if stop:
            control.sendall(b"S")


def check_connection(directory: Path, service: PersonalRuntime) -> None:
    try:
        with state_root(directory) as root:
            verify_service(root, service)
    except (OSError, ValueError):
        raise OSError("Cannot verify the personal connection") from None


def read_personal_profile(directory: Path) -> tuple[PersonalRuntime, str]:
    with state_root(directory) as root:
        service = read_runtime(root)
        verify_service(root, service)
        return service, personal_token(root)
