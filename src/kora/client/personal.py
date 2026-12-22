import fcntl
import os
import stat
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from kora.client.transport import TOKEN
from kora.models.console import is_loopback_http_origin
from kora.protocols.identity_records import Pid, ProcessIdentity

STATE_VARIABLE = "KORA_STATE_DIR"
RUNTIME = "runtime.json"
LOG = "service.log"
CREDENTIALS = "credentials"
DATA = ".kora-data"
PRIVATE_LIMIT = 4096


class PersonalRuntime(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    url: str
    namespace: Literal["default"] = "default"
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
        info = os.fstat(fd)
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
            or (
                not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
            )
        ):
            raise ValueError("Unsafe personal state")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def state_root(directory: Path, *, create: bool = False) -> Generator[int, None, None]:
    if not directory.is_absolute() or ".." in directory.parts or not directory.name:
        raise ValueError("Invalid personal directory")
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
            if os.fstat(parent).st_uid not in (0, os.getuid()):
                raise ValueError("Unsafe personal directory owner")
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


def read_personal_profile(directory: Path) -> tuple[str, str]:
    with state_root(directory) as root:
        service = read_runtime(root)
        if (
            os.getpgid(service.pid) != service.pid
            or os.getsid(service.pid) != service.pid
            or not state_locked(root)
            or not state_locked(root, LOG)
        ):
            raise ValueError("Stale personal service")
        return service.url, personal_token(root)
