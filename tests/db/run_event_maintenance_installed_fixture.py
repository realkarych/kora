import asyncio
import fcntl
import json
import os
import pwd
import selectors
import shutil
import signal
import ssl
import stat
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal
from uuid import uuid4

import httpx
import pytest
from pydantic import TypeAdapter

from kora.db.connection import Database
from kora.db.first_claim_catalog_v1 import CATALOG_TABLE_NAMES
from kora.db.run_event_maintenance_admission import (
    CONTROL_LOCK,
    PREDECESSOR_REVISION,
    PROFILE_PATH,
    RELEASE_EVIDENCE,
    MaintenanceProfile,
    MaintenanceProof,
    PositionMaintenanceRefused,
    require_unreleased,
    sqlite_main_admit,
)
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.models.run_events import RunEvent, RunEventPage
from kora.sqlite.driver import Connection as NativeConnection
from tests.api.test_packaging import (
    TLS_EVENTS_NAMESPACE,
    api_environment,
    diagnostics,
    https_environment,
    installed_core,
    read_bound_port,
    refusal_reason,
    seed_installed_run_events,
    terminate_installed_api,
    unused_loopback_port,
    write_tls_material,
)
from tests.db.predecessor import PredecessorInstallation
from tests.db.run_event_installed_preparation_probe import (
    POSITIONS_SQL,
    REVISION_SQL,
    TRANSITION_SQL,
    PreparationCut,
    SavedPositions,
)
from tests.db.run_event_position_claim_witness import (
    issue_installed_claim,
    replay_installed_claim,
)
from tests.support.databases import sqlite_settings

PROCESS_SECONDS = 20
FIXTURE_SECONDS = 75
RELEASE_SECONDS = 2
FIXTURE_DEADLINE: ContextVar[float] = ContextVar("fixture_deadline")
MaintenanceCheckpoint = Literal[
    "original_restored",
    "prepared",
    "released",
    "successor_https",
    "trigger",
    "admission",
]
LATE_EVENT_ID = "0" * 26
ROLLED_BACK_EVENT_ID = "0" * 25 + "3"
POSITIONS_JSON = TypeAdapter(SavedPositions)
FROZEN_EVENT_IDS = TypeAdapter(tuple[tuple[str | None, str], ...])
PREPARATION_PROBE = Path(__file__).with_name("run_event_installed_preparation_probe.py")
FROZEN_EVENTS_SQL = (
    "SELECT run_id, id FROM main.event "
    "ORDER BY run_id COLLATE BINARY, id COLLATE BINARY"
)
LIVE_WRITER = """
import asyncio
from sqlalchemy import text
from kora.db.connection import Database, parse_database_url
import os
import sys

async def hold():
    database = Database(parse_database_url(os.environ["KORA_DATABASE_URL"]))
    idle_reader = sys.argv[1] == "idle"
    try:
        unit = database.read_transaction() if idle_reader else database.transaction()
        async with unit as connection:
            if idle_reader:
                (await connection.execute(text("SELECT id FROM event LIMIT 1"))).close()
            else:
                (await connection.execute(text(
                    "INSERT INTO event (id, namespace_id, run_id, node_instance_id, "
                    "attempt_id, kind, actor, payload, at, created_at, updated_at) "
                    "SELECT :late, namespace_id, run_id, node_instance_id, "
                    "attempt_id, kind, actor, payload, at, created_at, updated_at "
                    "FROM event WHERE id = :earlier"
                ), {"late": sys.argv[1], "earlier": sys.argv[2]})).close()
            sys.stdout.write("ready\\n")
            sys.stdout.flush()
            if sys.stdin.readline(16) != "commit\\n":
                raise ValueError("The original transaction was cancelled.")
            if idle_reader:
                (await connection.execute(text("SELECT id FROM event LIMIT 1"))).close()
    finally:
        await database.close()

asyncio.run(hold())
"""
ARTIFACT_ID = """
from hashlib import sha256
from importlib.metadata import distribution
import sys

record = distribution("kora").read_text("RECORD")
assert record is not None
sys.stdout.write(sha256(record.encode()).hexdigest())
"""
INSTALLATION_PATHS = """
import json
import sys
from importlib.metadata import distribution
from pathlib import Path

base, environment = map(Path, sys.argv[1:])
assert Path(sys.base_prefix).resolve() == base
assert Path(sys.prefix).resolve() == environment
assert Path(json.__file__).resolve().is_relative_to(base)
assert Path(distribution("kora").locate_file("")).resolve().is_relative_to(environment)
"""
DENY_EVIDENCE_WRITE = """
import sys
from pathlib import Path

for argument in sys.argv[1:]:
    protected = Path(argument)
    replacement = protected.with_name("replacement.json")
    try:
        with protected.open("ab"):
            pass
    except PermissionError:
        pass
    else:
        raise ValueError("The successor can write operator evidence.")
    try:
        with replacement.open("xb"):
            pass
    except PermissionError:
        pass
    else:
        replacement.unlink()
        raise ValueError("The successor can create replacement operator evidence.")
    try:
        protected.rename(replacement)
    except PermissionError:
        pass
    else:
        replacement.rename(protected)
        raise ValueError("The successor can rename operator evidence.")
"""


def process_timeout() -> float:
    remaining = FIXTURE_DEADLINE.get() - monotonic()
    if remaining <= 0:
        raise TimeoutError("The installed maintenance fixture reached its deadline.")
    return min(PROCESS_SECONDS, remaining)


@dataclass(frozen=True)
class InstalledProcess:
    python: Path
    uid: int
    gid: int

    @property
    def installation_directory(self) -> Path:
        return self.python.parent.parent

    def command(self, *arguments: str) -> tuple[str, ...]:
        return (str(self.python), "-I", "-m", "kora", *arguments)

    def call(
        self, arguments: Sequence[str], environment: dict[str, str]
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            (str(self.python), "-I", *arguments),
            cwd=self.installation_directory,
            env=environment,
            user=self.uid,
            group=self.gid,
            extra_groups=[],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=process_timeout(),
        )

    def artifact(self) -> str:
        result = self.call(("-c", ARTIFACT_ID), api_environment(None))
        value = require_exit(result, 0).decode()
        assert len(value) == 64
        return value

    def require_installation(self, base: Path) -> None:
        result = self.call(
            ("-c", INSTALLATION_PATHS, str(base), str(self.installation_directory)),
            api_environment(None),
        )
        assert require_exit(result, 0) == b""


@contextmanager
def disposable_installation() -> Generator[Path]:
    if os.geteuid() != 0 or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("The witness requires its disposable hosted owner.")
    parent = Path("/private/var") if sys.platform == "darwin" else Path("/var/lib")
    with TemporaryDirectory(prefix="kora-position-witness-", dir=parent) as directory:
        root = Path(directory)
        root.chmod(0o755)
        profile_directory = PROFILE_PATH.parent
        profile_directory.mkdir(mode=0o755)
        try:
            yield root
        finally:
            PROFILE_PATH.unlink(missing_ok=True)
            profile_directory.rmdir()


def copy_readable_tree(source: Path, destination: Path) -> None:
    shutil.copytree(source, destination, symlinks=True)
    for directory, _, files in os.walk(destination):
        current = Path(directory)
        current.chmod(0o755)
        for name in files:
            file = current / name
            mode = file.lstat().st_mode
            if stat.S_ISREG(mode):
                permissions = 0o755 if mode & 0o111 else 0o644
                if stat.S_IMODE(mode) != permissions:
                    file.chmod(permissions)


def copy_installation(
    python: Path, destination: Path, base: Path, staged_base: Path
) -> Path:
    assert python.parent.name == "bin"
    copy_readable_tree(python.parent.parent, destination)
    bin_directory = destination / "bin"
    config = destination / "pyvenv.cfg"
    assert stat.S_ISDIR(bin_directory.lstat().st_mode)
    assert stat.S_ISREG(config.lstat().st_mode)
    for executable in python.parent.glob("python*"):
        if executable.is_symlink():
            target = executable.resolve(strict=True).relative_to(base)
            alias = bin_directory / executable.name
            alias.unlink()
            alias.symlink_to(staged_base / target)

    lines = config.read_text(encoding="utf-8").splitlines()
    (home,) = [line for line in lines if line.startswith("home = ")]
    original_home = Path(home.removeprefix("home = ")).resolve(strict=True)
    staged_home = staged_base / original_home.relative_to(base)
    lines[lines.index(home)] = f"home = {staged_home}"
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    staged = bin_directory / python.name
    assert staged.resolve(strict=True).is_relative_to(staged_base)
    return staged


def write_evidence(path: Path, value: dict[str, object]) -> None:
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, separators=(",", ":"))
        output.flush()
        os.fsync(output.fileno())
    path.chmod(0o644)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextmanager
def replace_profile(profile: dict[str, object]) -> Generator[None]:
    saved = PROFILE_PATH.with_name("original-profile.json")
    PROFILE_PATH.rename(saved)
    try:
        write_evidence(PROFILE_PATH, profile)
        yield
    finally:
        saved.replace(PROFILE_PATH)


def db_environment(path: Path) -> dict[str, str]:
    return api_environment(str(sqlite_settings(path).url))


@dataclass(frozen=True)
class DatabaseFile:
    name: str
    digest: bytes
    identity: tuple[int, ...]


def database_files(path: Path) -> tuple[DatabaseFile, ...]:
    observed: list[DatabaseFile] = []
    for file in sorted(path.parent.iterdir()):
        if file.name == path.name or file.name.startswith(path.name + "-"):
            status = file.stat()
            identity = (
                status.st_dev,
                status.st_ino,
                status.st_mode,
                status.st_uid,
                status.st_gid,
                status.st_ctime_ns,
            )
            observed.append(
                DatabaseFile(file.name, sha256(file.read_bytes()).digest(), identity)
            )
    return tuple(observed)


@contextmanager
def observe_database(
    path: Path, snapshot: Literal["immutable", "live"] = "immutable"
) -> Generator[NativeConnection]:
    with closing(NativeConnection()) as connection:
        connection.open(path, True, 0, sqlite_main_admit(path), snapshot=snapshot)
        yield connection


def catalog_snapshot(path: Path) -> tuple[object, ...]:
    with observe_database(path) as reader:
        with closing(
            reader.execute(
                "SELECT name, sql FROM sqlite_schema WHERE name IN (?, ?, ?, ?) "
                "AND type = 'table' ORDER BY name",
                CATALOG_TABLE_NAMES,
            )
        ) as schema:
            definitions = schema.fetchall()
        with closing(
            reader.execute(
                "SELECT descriptor_sha256, descriptor "
                "FROM first_claim_renderer_behavior "
                "ORDER BY descriptor_sha256"
            )
        ) as saved:
            data = saved.fetchall()
    assert len(definitions) == len(CATALOG_TABLE_NAMES)
    assert len(data) == 1
    return (*definitions, *data)


async def seed_retained_catalog(path: Path) -> None:
    database = Database(sqlite_settings(path))
    descriptor = b'{"profile":"position-maintenance-fixture"}'
    try:
        async with database.transaction() as writer:
            (
                await writer.exec_driver_sql(
                    "INSERT INTO first_claim_renderer_behavior "
                    "(descriptor_sha256, descriptor) VALUES (?, ?)",
                    (sha256(descriptor).digest(), descriptor),
                )
            ).close()
    finally:
        await database.close()


def keep_settled_wal_only(path: Path, operator: InstalledProcess) -> None:
    main, shm, wal = database_files(path)
    assert (main.name, shm.name, wal.name) == (
        path.name,
        path.name + "-shm",
        path.name + "-wal",
    )
    wal_status = path.with_name(wal.name).lstat()
    assert (wal_status.st_mode, wal_status.st_uid, wal_status.st_nlink) == (
        stat.S_IFREG | 0o600,
        operator.uid,
        1,
    )
    assert wal_status.st_size > 0
    path.with_name(shm.name).unlink()
    assert database_files(path) == (main, wal)


async def interrupt_installed_preparation(
    operator: InstalledProcess,
    path: Path,
    prepare: tuple[str, ...],
    cut: PreparationCut,
) -> SavedPositions:
    assert prepare[:2] == ("-m", "kora")
    child = await asyncio.create_subprocess_exec(
        str(operator.python),
        "-I",
        str(PREPARATION_PROBE),
        cut,
        *prepare[2:],
        cwd=operator.installation_directory,
        env=db_environment(path),
        user=operator.uid,
        group=operator.gid,
        extra_groups=[],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(process_timeout()):
            assert child.stdout is not None
            notice = await child.stdout.readline()
            if not notice:
                _, stderr = await child.communicate()
                raise AssertionError(stderr.decode(errors="replace"))
            child.kill()
            output, errors = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            async with asyncio.timeout(RELEASE_SECONDS):
                await child.communicate()
    assert child.returncode == -signal.SIGKILL, errors
    assert output == b""
    return POSITIONS_JSON.validate_json(notice)


async def resume_installed_preparation(
    operator: InstalledProcess,
    path: Path,
    prepare: tuple[str, ...],
    binding: tuple[str, str],
    successor_artifact: str,
    cut: PreparationCut,
) -> None:
    prefix = await interrupt_installed_preparation(operator, path, prepare, cut)
    assert prefix
    assert tuple(item.name for item in database_files(path)) == (
        path.name,
        path.name + "-shm",
        path.name + "-wal",
    )
    if cut is PreparationCut.CHECKPOINT:
        keep_settled_wal_only(path, operator)
    files = database_files(path)
    with observe_database(path) as reader:
        with closing(reader.execute(REVISION_SQL)) as stamp:
            assert stamp.fetchone() == (POSITION_REVISION,)
        with closing(reader.execute(TRANSITION_SQL)) as transition:
            assert transition.fetchone() == (*binding, 0)
        with closing(reader.execute(POSITIONS_SQL)) as positions:
            checkpointed = prefix if cut is PreparationCut.CHECKPOINT else ()
            assert tuple(positions.fetchall()) == checkpointed
    mode = "immutable" if cut is PreparationCut.CHECKPOINT else "live"
    with observe_database(path, mode) as reader:
        with closing(reader.execute(POSITIONS_SQL)) as positions:
            assert tuple(positions.fetchall()) == prefix
        with closing(reader.execute(FROZEN_EVENTS_SQL)) as events:
            frozen_events = FROZEN_EVENT_IDS.validate_python(
                tuple(events.fetchall()), strict=True
            )
    expected = tuple(
        (run_id, position, event[1])
        for run_id, group in groupby(frozen_events, key=lambda event: event[0])
        if run_id is not None
        for position, event in enumerate(group, start=1)
    )
    assert set(prefix).issubset(expected)
    assert database_files(path) == files
    require_maintenance(
        operator.call(prepare, db_environment(path)),
        "prepared",
        str(path),
        prepare[-1],
        successor_artifact,
    )
    assert tuple(item.name for item in database_files(path)) == (path.name,)
    with observe_database(path) as reader:
        with closing(reader.execute(TRANSITION_SQL)) as transition:
            assert transition.fetchone() == (*binding, 1)
        with closing(reader.execute(POSITIONS_SQL)) as positions:
            assert tuple(positions.fetchall()) == expected
        with closing(reader.execute(FROZEN_EVENTS_SQL)) as events:
            assert tuple(events.fetchall()) == frozen_events


def restore_held_image(
    control: Path, backup: Path, database: Path, original: InstalledProcess
) -> None:
    with (control / CONTROL_LOCK).open("rb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        directory = os.open(control, os.O_DIRECTORY | os.O_RDONLY)
        try:
            require_unreleased(directory)
            shutil.copyfile(backup, database)
            transfer_directory(database.parent, database, original)
        finally:
            os.close(directory)


@contextmanager
def original_owner(
    owner: InstalledProcess, path: Path, earlier_id: str, event_id: str
) -> Generator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(
        (str(owner.python), "-I", "-c", LIVE_WRITER, event_id, earlier_id),
        cwd=owner.installation_directory,
        env=db_environment(path),
        user=owner.uid,
        group=owner.gid,
        extra_groups=[],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        with selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            assert ready.select(process_timeout())
            status = os.read(process.stdout.fileno(), 16)
        if status != b"ready\n":
            _, errors = process.communicate(timeout=process_timeout())
            raise AssertionError(errors.decode(errors="replace"))
        yield process
    finally:
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=RELEASE_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=RELEASE_SECONDS)
        finally:
            for channel in (process.stdin, process.stdout, process.stderr):
                if channel is not None:
                    channel.close()


async def read_https_events(
    owner: InstalledProcess,
    path: Path,
    page: tuple[RunEvent, ...],
    credential: str,
    tls: Path,
) -> None:
    material = write_tls_material(tls)
    material.key.chmod(0o600)
    for file in (material.certificate, material.key):
        os.chown(file, owner.uid, owner.gid)
    assert material.key.stat().st_mode & 0o077 == 0
    port = unused_loopback_port()
    profile = https_environment(material, port)
    process = await asyncio.create_subprocess_exec(
        *owner.command("api", "--port", str(port)),
        cwd=owner.installation_directory,
        env={**db_environment(path), **profile},
        user=owner.uid,
        group=owner.gid,
        extra_groups=[],
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        actual_port, early = await read_bound_port(process)
        assert actual_port == port, early
        trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        trust.load_verify_locations(material.authority)
        async with httpx.AsyncClient(
            base_url=f"https://127.0.0.1:{port}",
            verify=trust,
            trust_env=False,
            timeout=PROCESS_SECONDS,
        ) as client:
            result = await client.get(
                f"/api/v1/namespaces/{TLS_EVENTS_NAMESPACE}/runs/{page[0].run_id}/events",
                headers={"Authorization": f"Bearer {credential}"},
            )
            assert result.status_code == 200
            observed = RunEventPage.model_validate_json(result.content)
            assert observed.items == page
            assert observed.next_cursor is None
    finally:
        stdout, stderr = await terminate_installed_api(process)
    assert process.returncode == 0, stderr
    assert stdout == b""


def require_exit(result: subprocess.CompletedProcess[bytes], code: int) -> bytes:
    assert result.returncode == code, result.stderr[-16_384:].decode(errors="replace")
    return result.stdout


def require_maintenance(
    result: subprocess.CompletedProcess[bytes], expected: str, *private: str
) -> None:
    stdout = require_exit(result, 0 if expected == "prepared" else 78)
    assert stdout == (
        POSITION_REVISION.encode() + b"\n" if expected == "prepared" else b""
    )
    assert [
        item["outcome"]
        for item in diagnostics(result.stderr)
        if item["event"] == "db.run_event_positions.maintenance"
    ] == [expected]
    assert all(value.encode() not in result.stderr for value in private)


def transfer_directory(directory: Path, path: Path, owner: InstalledProcess) -> None:
    os.chown(directory, owner.uid, owner.gid)
    os.chown(path, owner.uid, owner.gid)
    directory.chmod(0o700)
    path.chmod(0o600)


@contextmanager
def transfer_held_metadata(
    path: Path, operator: InstalledProcess, original: InstalledProcess
) -> Generator[tuple[DatabaseFile, ...]]:
    sidecars = tuple(
        path.with_name(file.name)
        for file in database_files(path)
        if file.name != path.name
    )
    try:
        transfer_directory(path.parent, path, operator)
        for sidecar in sidecars:
            os.chown(sidecar, operator.uid, operator.gid)
        assert path.parent.stat().st_uid == operator.uid
        held = database_files(path)
        assert all(file.identity[3] == operator.uid for file in held)
        yield held
    finally:
        for sidecar in sidecars:
            os.chown(sidecar, original.uid, original.gid)
        transfer_directory(path.parent, path, original)


def restore_binding(image: bytes, history: tuple[RunEvent, ...]) -> dict[str, str]:
    return {
        "verified_image": image.hex(),
        "isolated_verification": sha256(
            json.dumps([item.id for item in history]).encode()
        ).hexdigest(),
    }


async def assert_incompatible_predecessor_refused(
    control: Path,
    backup: Path,
    operator: InstalledProcess,
    prepare: tuple[str, ...],
    proof: dict[str, object],
    old_uid: int,
    name: str,
    statement: str,
) -> None:
    alternate = backup.parent.parent / name
    alternate.mkdir(mode=0o700)
    target = alternate / backup.name
    shutil.copy2(backup, target)
    legacy = Database(sqlite_settings(target))
    try:
        async with legacy.transaction() as connection:
            (await connection.exec_driver_sql(statement)).close()
    finally:
        await legacy.close()
    before = database_files(target)
    assert tuple(file.name for file in before) == (target.name,)
    status = target.stat()
    alternate_proof = control / f"{name}.json"
    write_evidence(
        alternate_proof,
        {
            **proof,
            "database": {
                "backend": "sqlite",
                "path": str(target),
                "device": status.st_dev,
                "inode": status.st_ino,
                "old_uid": old_uid,
            },
        },
    )
    require_maintenance(
        operator.call((*prepare[:-1], str(alternate_proof)), db_environment(target)),
        "refused",
        str(target),
        str(alternate_proof),
    )
    assert database_files(target) == before


async def managed_transition(
    root: Path,
    original: InstalledProcess,
    successor: InstalledProcess,
    checkpoint: Callable[[MaintenanceCheckpoint], None],
) -> None:
    live = root / "live"
    live.mkdir(mode=0o700)
    database = live / "metadata.db"
    original_env = db_environment(database)
    upgrade = ("-m", "kora", "db", "upgrade")
    original_setup = InstalledProcess(original.python, 0, 0)
    assert require_exit(original_setup.call(upgrade, original_env), 0) == (
        PREDECESSOR_REVISION.encode() + b"\n"
    )
    transfer_directory(live, database, original)
    claim = await issue_installed_claim(
        original.python, original.uid, original.gid, database, root
    )
    credential, existing = await seed_installed_run_events(sqlite_settings(database))
    await seed_retained_catalog(database)
    original_catalog = catalog_snapshot(database)
    tls = root / "tls"
    tls.mkdir(mode=0o755)
    await read_https_events(original, database, existing, credential, tls)

    control = root / "control"
    control.mkdir(mode=0o755)
    lock = control / CONTROL_LOCK
    lock.touch(mode=0o600, exist_ok=False)
    control_stat = control.stat()
    installation = uuid4().hex
    profile: dict[str, object] = {
        "format": "kora.run-event-maintenance-profile/1",
        "installation": installation,
        "control_directory": str(control),
        "control_device": control_stat.st_dev,
        "control_inode": control_stat.st_ino,
        "operator_uid": 0,
        "successor_uid": successor.uid,
    }
    write_evidence(PROFILE_PATH, profile)

    operator = InstalledProcess(successor.python, 0, 0)
    proof_file = control / "hold.json"
    prepare = (
        "-m",
        "kora",
        "db",
        "prepare-run-event-positions",
        "--proof",
        str(proof_file),
    )
    copied_event = existing[0].id.removeprefix("event_")
    with original_owner(
        original, database, copied_event, ROLLED_BACK_EVENT_ID
    ) as denied:
        stdout, stderr = denied.communicate(b"rollback\n", timeout=process_timeout())
        assert denied.returncode == 1, stderr
        assert stdout == b""
    await read_https_events(original, database, existing, credential, tls)

    main = database.stat()
    database_identity: dict[str, object] = {
        "backend": "sqlite",
        "path": str(database),
        "device": main.st_dev,
        "inode": main.st_ino,
        "old_uid": original.uid,
    }
    proof: dict[str, object] = {
        "format": "kora.run-event-maintenance-proof/1",
        "operation": uuid4().hex,
        "phase": "held",
        "installation": installation,
        "fence_generation": uuid4().hex,
        "predecessor": PREDECESSOR_REVISION,
        "successor": POSITION_REVISION,
        "predecessor_artifact": original.artifact(),
        "successor_artifact": successor.artifact(),
        "original_cohort": sha256(
            f"{original.uid}:{original.gid}".encode()
        ).hexdigest(),
        "database": database_identity,
    }
    premature = control / "unsettled.json"
    preceding = database_files(database)
    assert tuple(file.name for file in preceding) == (database.name,)
    write_evidence(
        premature, {**proof, "restore": restore_binding(preceding[0].digest, existing)}
    )
    premature_command = (*prepare[:-1], str(premature))
    with original_owner(original, database, copied_event, "idle") as idle:
        with transfer_held_metadata(database, operator, original) as opened:
            require_maintenance(
                operator.call(premature_command, original_env),
                "refused",
                str(database),
                str(premature),
            )
            assert database_files(database) == opened
        stdout, stderr = idle.communicate(b"commit\n", timeout=process_timeout())
        assert idle.returncode == 0, stderr
        assert stdout == b""

    with original_owner(original, database, copied_event, LATE_EVENT_ID) as writer:
        with transfer_held_metadata(database, operator, original) as held:
            require_exit(operator.call(upgrade, original_env), 78)
            require_maintenance(
                operator.call(prepare, original_env),
                "refused",
                str(database),
                str(proof_file),
            )
            require_maintenance(
                operator.call(premature_command, original_env),
                "refused",
                str(database),
                str(premature),
            )
            assert database_files(database) == held
        stdout, stderr = writer.communicate(b"commit\n", timeout=process_timeout())
        assert writer.returncode == 0, stderr
        assert stdout == b""

    late = existing[0].model_copy(update={"id": f"event_{LATE_EVENT_ID}"})
    final_page = (*existing, late)
    files = database_files(database)
    assert tuple(file.name for file in files) == (database.name,)
    retained = root / "restore"
    retained.mkdir(mode=0o700)
    backup = retained / database.name
    shutil.copy2(database, backup)
    assert sha256(backup.read_bytes()).digest() == files[0].digest
    isolated = root / "isolated-restore"
    isolated.mkdir(mode=0o700)
    restored = isolated / database.name
    shutil.copy2(backup, restored)
    transfer_directory(isolated, restored, original)
    await read_https_events(original, restored, final_page, credential, tls)
    assert catalog_snapshot(restored) == original_catalog
    await replay_installed_claim(
        original.python, original.uid, original.gid, restored, claim
    )
    with original_owner(original, restored, copied_event, "idle") as retained_owner:
        transfer_directory(isolated, restored, operator)
        forbidden = original.call(upgrade, db_environment(restored))
        assert forbidden.returncode != 0
        assert forbidden.stdout == b""
        stdout, stderr = retained_owner.communicate(
            b"commit\n", timeout=process_timeout()
        )
        assert retained_owner.returncode == 0, stderr
        assert stdout == b""
    assert sha256(backup.read_bytes()).digest() == files[0].digest

    transfer_directory(live, database, operator)
    fenced_files = database_files(database)
    assert tuple(file.digest for file in fenced_files) == (files[0].digest,)
    blocked_old = original.call(upgrade, original_env)
    assert blocked_old.returncode != 0
    assert blocked_old.stdout == b""
    assert database_files(database) == fenced_files
    proof["restore"] = restore_binding(files[0].digest, final_page)
    write_evidence(proof_file, proof)
    proven = MaintenanceProof.model_validate(proof)
    binding = proven.binding(MaintenanceProfile.model_validate(profile))
    require_exit(operator.call(upgrade, original_env), 78)
    shared_principal = control / "shared-principal.json"
    write_evidence(
        shared_principal,
        {**proof, "database": {**database_identity, "old_uid": successor.uid}},
    )
    require_exit(
        operator.call((*prepare[:-1], str(shared_principal)), original_env), 78
    )
    assert database_files(database) == fenced_files
    for name, statement in (
        (
            "incompatible",
            "ALTER TABLE run RENAME COLUMN namespace_id TO old_namespace_id",
        ),
        ("position-collision", "CREATE TABLE run_event_position (retained TEXT)"),
    ):
        await assert_incompatible_predecessor_refused(
            control, backup, operator, prepare, proof, original.uid, name, statement
        )
    with replace_profile({**profile, "control_directory": str(control) + "\0"}):
        require_maintenance(
            operator.call(prepare, original_env),
            "refused",
            str(database),
            str(proof_file),
        )
    assert database_files(database) == fenced_files
    assert not await interrupt_installed_preparation(
        operator, database, prepare, PreparationCut.MIGRATION
    )
    pending_migration = database_files(database)
    with observe_database(database, "live") as reader:
        with closing(reader.execute(REVISION_SQL)) as stamp:
            assert stamp.fetchone() == (POSITION_REVISION,)
        with closing(reader.execute(TRANSITION_SQL)) as transition:
            assert transition.fetchone() == (*binding, 0)
    assert database_files(database) == pending_migration
    keep_settled_wal_only(database, operator)
    with (
        observe_database(database) as reader,
        closing(reader.execute(REVISION_SQL)) as stamp,
    ):
        assert stamp.fetchone() == (PREDECESSOR_REVISION,)
    uncheckpointed = database_files(database)
    require_maintenance(
        operator.call(prepare, original_env), "refused", str(database), str(proof_file)
    )
    assert database_files(database) == uncheckpointed
    database.with_name(database.name + "-wal").unlink()
    restore_held_image(control, backup, database, original)
    transfer_directory(live, database, operator)
    await resume_installed_preparation(
        operator,
        database,
        prepare,
        binding,
        proven.successor_artifact,
        PreparationCut.BACKFILL,
    )
    require_maintenance(
        operator.call(prepare, original_env),
        "prepared",
        str(database),
        str(proof_file),
        str(proof["successor_artifact"]),
    )

    held_files = database_files(database)
    assert tuple(file.name for file in held_files) == (database.name,)
    assert held_files[0].digest != files[0].digest
    restore_held_image(control, backup, database, original)
    restored_files = database_files(database)
    assert tuple(file.digest for file in restored_files) == (files[0].digest,)
    assert restored_files[0].identity[:2] == held_files[0].identity[:2]
    await replay_installed_claim(
        original.python, original.uid, original.gid, database, claim
    )
    checkpoint("original_restored")
    transfer_directory(live, database, operator)
    await resume_installed_preparation(
        operator,
        database,
        prepare,
        binding,
        proven.successor_artifact,
        PreparationCut.CHECKPOINT,
    )
    checkpoint("prepared")
    assert catalog_snapshot(database) == original_catalog

    other_control = root / "other-control"
    other_control.mkdir(mode=0o755)
    other_lock = other_control / CONTROL_LOCK
    other_lock.touch(mode=0o600, exist_ok=False)
    other_stat = other_control.stat()
    changed_profile = {
        **profile,
        "control_directory": str(other_control),
        "control_device": other_stat.st_dev,
        "control_inode": other_stat.st_ino,
    }
    other_proof = other_control / proof_file.name
    write_evidence(other_proof, proof)
    before_drift = database_files(database)
    with replace_profile(changed_profile):
        require_maintenance(
            operator.call((*prepare[:-1], str(other_proof)), original_env),
            "refused",
            str(database),
            str(other_proof),
        )
    assert database_files(database) == before_drift

    transfer_directory(live, database, successor)
    port = unused_loopback_port()
    staged_files = database_files(database)
    staged = successor.call(("-m", "kora", "api", "--port", str(port)), original_env)
    require_exit(staged, 78)
    assert refusal_reason(staged)
    assert database_files(database) == staged_files

    released = {**proof, "phase": "released"}
    with other_lock.open("rb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        write_evidence(other_control / RELEASE_EVIDENCE, released)
    with replace_profile(changed_profile):
        foreign = successor.call(
            ("-m", "kora", "api", "--port", str(port)), original_env
        )
        require_exit(foreign, 78)
        assert refusal_reason(foreign) == refusal_reason(staged)
        assert database_files(database) == staged_files
    with lock.open("rb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        write_evidence(control / RELEASE_EVIDENCE, released)
    with pytest.raises(PositionMaintenanceRefused):
        restore_held_image(control, backup, database, original)
    assert database_files(database) == staged_files
    require_exit(
        successor.call(
            (
                "-c",
                DENY_EVIDENCE_WRITE,
                str(control / RELEASE_EVIDENCE),
                str(PROFILE_PATH),
            ),
            original_env,
        ),
        0,
    )
    require_maintenance(
        operator.call(prepare, original_env), "refused", str(database), str(proof_file)
    )
    checkpoint("released")
    await read_https_events(successor, database, final_page, credential, tls)
    checkpoint("successor_https")
    assert catalog_snapshot(database) == original_catalog
    fresh = await issue_installed_claim(
        successor.python,
        successor.uid,
        successor.gid,
        database,
        root,
        positioned=True,
        prior=claim,
        checkpoint=checkpoint,
    )
    assert fresh.claim.attempt_id != claim.claim.attempt_id
    positioned = fresh.rows.positions
    assert positioned is not None
    assert positioned.high_water == len(positioned.positions)
    assert tuple(item[0] for item in positioned.positions) == tuple(
        range(1, positioned.high_water + 1)
    )
    assert positioned.positions[-1][1:] == (fresh.rows.claimed["id"], "attempt.claimed")


async def run_managed_transition(
    root: Path, base: Path, original: InstalledProcess, successor: InstalledProcess
) -> None:
    deadline = monotonic() + FIXTURE_SECONDS
    token = FIXTURE_DEADLINE.set(deadline)
    remaining_ms: dict[MaintenanceCheckpoint, int] = {}

    def checkpoint(stage: MaintenanceCheckpoint) -> None:
        remaining_ms[stage] = round((deadline - monotonic()) * 1000)

    timeout = asyncio.timeout(FIXTURE_SECONDS)
    nested_timeout = False
    try:
        async with timeout:
            try:
                original.require_installation(base)
                successor.require_installation(base)
                await managed_transition(root, original, successor, checkpoint)
            except TimeoutError:
                nested_timeout = True
                raise
    except TimeoutError as error:
        if not nested_timeout and timeout.expired():
            stages = " ".join(
                f"{stage}={remaining}" for stage, remaining in remaining_ms.items()
            )
            error.add_note(f"Managed SQLite remaining milliseconds: {stages}")
        raise
    finally:
        FIXTURE_DEADLINE.reset(token)


def main(arguments: Sequence[str]) -> None:
    predecessor_path, successor_path, successor_uid, successor_gid = arguments
    old = pwd.getpwnam("nobody")
    uid, gid = int(successor_uid), int(successor_gid)
    assert uid not in (0, old.pw_uid)
    with disposable_installation() as root:
        base = Path(sys.base_prefix).resolve(strict=True)
        staged_base = root / "python"
        copy_readable_tree(base, staged_base)
        original = InstalledProcess(
            copy_installation(
                Path(predecessor_path), root / "predecessor", base, staged_base
            ),
            old.pw_uid,
            old.pw_gid,
        )
        successor = InstalledProcess(
            copy_installation(
                Path(successor_path), root / "successor", base, staged_base
            ),
            uid,
            gid,
        )
        asyncio.run(run_managed_transition(root, staged_base, original, successor))


def test_installed_sqlite_managed_transition(
    core_wheel: Path,
    catalog_predecessor_installation: PredecessorInstallation,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    staging = tmp_path_factory.mktemp("kora-managed-position-artifacts")
    original = staging / "original"
    successor = staging / "successor"
    original.mkdir()
    successor.mkdir()
    original_python = installed_core(
        catalog_predecessor_installation.wheel, original, serve=True
    )
    successor_python = installed_core(core_wheel, successor, serve=True)
    completed = subprocess.run(
        (
            "/usr/bin/sudo",
            "-n",
            "/usr/bin/env",
            "GITHUB_ACTIONS=true",
            sys.executable,
            "-m",
            "tests.db.run_event_maintenance_installed_fixture",
            str(original_python),
            str(successor_python),
            str(os.getuid()),
            str(os.getgid()),
        ),
        check=False,
        capture_output=True,
        timeout=120,
    )
    assert require_exit(completed, 0) == b""


if __name__ == "__main__":
    main(sys.argv[1:])
