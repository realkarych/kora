import os
import select
import socket
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, PositiveInt, ValidationError

from kora.db.custody_models import CustodyUnavailable

API_UID: int = 65532
BINDING_LIMIT: int = 2048
PRIVATE_MIGRATIONS = Path(__file__).with_name("isolated_sqlite_migrations")
NAMESPACE_GATE = Path("/proc/sys/kernel/unprivileged_userns_clone")
CAPABILITY_FIELDS: tuple[str, ...] = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
FileIdentity = tuple[int, int]


class WitnessScopeClosed(RuntimeError):
    pass


class BindingRefusal(StrEnum):
    ABSENT = "absent"
    FOREIGN = "foreign"


class BindingRejected(WitnessScopeClosed):
    def __init__(self, reason: BindingRefusal) -> None:
        self.reason = reason
        super().__init__("the original private startup binding was refused")


def require(observed: bool, reason: str) -> None:
    if not observed:
        raise WitnessScopeClosed(reason)


def identity(info: os.stat_result) -> FileIdentity:
    return info.st_dev, info.st_ino


def native_identity(path: Path) -> FileIdentity:
    return identity(path.lstat())


def process_start(process: int) -> int:
    return int(Path(f"/proc/{process}/stat").read_text().rsplit(")", 1)[1].split()[19])


def mount_namespace() -> int:
    return Path("/proc/self/ns/mnt").stat().st_ino


def boot_identity() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process_status(process: int | str) -> dict[str, str]:
    return dict(
        line.split(":", 1)
        for line in Path(f"/proc/{process}/status").read_text().splitlines()
    )


def mount_entries() -> list[list[str]]:
    return [
        line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()
    ]


def owned_mounts(domain: Path, main: Path) -> tuple[int, int]:
    mounts = mount_entries()
    roots = [row for row in mounts if row[4] == str(domain)]
    targets = [row for row in mounts if row[4] == str(main)]
    require(len(roots) == len(targets) == 1, "the protected mounts are unavailable")
    root, target = roots[0], targets[0]
    require(
        root[0] != target[0]
        and root[2] == target[2]
        and root[3] == "/"
        and target[3] == "/backing/main.db"
        and {row[0] for row in mounts if row[2] == root[2]} == {root[0], target[0]}
        and all(
            row[6:8] == ["-", "ext4"] and "rw" in row[5].split(",")
            for row in (root, target)
        ),
        "the private ext4 file binding changed",
    )
    return int(root[0]), int(target[0])


class LaunchBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    launcher: PositiveInt
    launcher_start: PositiveInt
    boot: str
    namespace: PositiveInt
    mounts: tuple[int, int]
    directory: str
    ancestors: tuple[FileIdentity, ...]
    main: FileIdentity


def protected_directories(domain: Path) -> tuple[Path, ...]:
    return (
        *reversed(domain.parents),
        domain,
        domain / "backing",
        domain / "service",
        domain / "service" / "api",
    )


def assert_child_credentials() -> None:
    fields = process_status("self")
    require(
        sys.platform == "linux"
        and os.getuid() == os.geteuid() == API_UID
        and os.getgid() == os.getegid() == API_UID
        and not os.getgroups()
        and all(int(fields[key].strip(), 16) == 0 for key in CAPABILITY_FIELDS)
        and fields["NoNewPrivs"].strip() == "1"
        and {name for _, name in socket.if_nameindex()} == {"lo"},
        "the checked child lacks the disposable guest identity",
    )


@dataclass(frozen=True)
class LaunchScope:
    binding: LaunchBinding
    domain: Path
    main: Path
    parent_fd: int
    lifetime_fd: int

    def require_launcher(self) -> None:
        poll = select.poll()
        poll.register(self.parent_fd, select.POLLIN)
        poll.register(self.lifetime_fd, select.POLLIN)
        expected = self.binding
        require(
            not poll.poll(0)
            and os.getppid() == expected.launcher
            and process_start(expected.launcher) == expected.launcher_start
            and process_status(expected.launcher)["Uid"].split() == ["0"] * 4
            and boot_identity() == expected.boot
            and mount_namespace() == expected.namespace,
            "the original SQLite read scope was withdrawn",
        )


@contextmanager
def consume_binding(
    supplied_fd: int, lifetime_fd: int
) -> Generator[LaunchScope, None, None]:
    with os.fdopen(supplied_fd, "rb") as source:
        data = source.read(BINDING_LIMIT + 1)
    if not data:
        raise BindingRejected(BindingRefusal.ABSENT)
    require(
        len(data) <= BINDING_LIMIT,
        "the private SQLite startup binding is unavailable",
    )
    try:
        binding = LaunchBinding.model_validate_json(data)
    except ValidationError:
        raise WitnessScopeClosed(
            "the private SQLite startup binding is invalid"
        ) from None
    assert_child_credentials()
    if binding.launcher != os.getppid():
        raise BindingRejected(BindingRefusal.FOREIGN)
    domain = Path(binding.directory)
    require(
        domain.is_absolute() and ".." not in domain.parts,
        "the protected SQLite directory is inexact",
    )
    main = domain / "service" / "api" / "main.db"
    os.set_inheritable(lifetime_fd, False)
    if sys.platform == "linux":
        parent_fd = os.pidfd_open(binding.launcher)
        try:
            yield LaunchScope(binding, domain, main, parent_fd, lifetime_fd)
        finally:
            os.close(parent_fd)
    else:
        raise WitnessScopeClosed("the protected read requires Linux")


def verify_writable(launch: LaunchScope, parent: int) -> None:
    try:
        launch.require_launcher()
        main = launch.main
        paths = protected_directories(launch.domain)
        parents = tuple(path.lstat() for path in paths)
        current = main.lstat()
        if (
            not NAMESPACE_GATE.read_text().strip() == "0"
            or tuple(map(identity, parents)) != launch.binding.ancestors
            or not all(
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == 0
                and not info.st_mode & 0o022
                for info in parents[:-1]
            )
            or parents[-1].st_uid != API_UID
            or stat.S_IMODE(parents[-1].st_mode) != 0o700
            or identity(os.fstat(parent)) != identity(parents[-1])
            or owned_mounts(launch.domain, main) != launch.binding.mounts
            or identity(current) != launch.binding.main
            or not stat.S_ISREG(current.st_mode)
            or stat.S_IMODE(current.st_mode) != 0o600
            or current.st_uid != API_UID
            or current.st_nlink != 1
        ):
            raise CustodyUnavailable
    except (WitnessScopeClosed, OSError, KeyError, ValueError, IndexError):
        raise CustodyUnavailable from None
