from __future__ import annotations

import asyncio
import hashlib
import os
import re
import select
import shutil
import signal
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

PYTHON = ("/bin/bash", "scripts/ci/scaffold_lane.sh", "dependencies", "launcher")
SDK = ("/bin/bash", "scripts/ci/setup_pi_sdk_witness.sh", "launcher")
STOP_SECONDS = 5.0
REPOSITORY = Path(__file__).resolve().parents[2]


class SetupFailure(Exception):
    pass


@dataclass(frozen=True)
class Root:
    path: Path
    original: os.stat_result

    @classmethod
    def create(cls, temporary: Path, prefix: str) -> Root:
        path = Path(tempfile.mkdtemp(dir=temporary, prefix=prefix))
        return cls(path, path.lstat())

    def check(self) -> None:
        current = self.path.lstat()
        if (
            not os.path.samestat(current, self.original)
            or not stat.S_ISDIR(current.st_mode)
            or current.st_uid != os.getuid()
            or current.st_mode & 0o077
            or self.path.resolve(strict=True) != self.path
        ):
            raise SetupFailure("directory identity")

    def remove(self) -> None:
        self.check()
        if not shutil.rmtree.avoids_symlink_attacks:
            raise SetupFailure("unsafe removal")
        shutil.rmtree(self.path)


def read_file(path: Path, limit: int = 8192) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not 0 < info.st_size <= limit
        ):
            raise SetupFailure("output file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise SetupFailure("output size")
        return data


def manifest(stage: Path) -> str:
    installed = stage / "installed"
    if installed.resolve(strict=True) != installed or not installed.is_dir():
        raise SetupFailure("aliased SDK path")
    data = read_file(stage / "manifest.json", 4 * 1024 * 1024)
    return hashlib.sha256(data).hexdigest()


def validated_outputs(scratch: Root, constraints: Root, sdk: Root) -> str:
    for root in (scratch, constraints, sdk):
        root.check()
    locked = (constraints.path / "constraints.txt").lstat()
    if (
        not stat.S_ISREG(locked.st_mode)
        or locked.st_nlink != 1
        or locked.st_uid != os.getuid()
        or not locked.st_size
    ):
        raise SetupFailure("build constraints")
    ordinary = sdk.path / "ordinary"
    expected = manifest(ordinary) + "\n"
    if read_file(sdk.path / "ordinary-manifest.sha256") != expected.encode():
        raise SetupFailure("ordinary manifest")
    witness = manifest(sdk.path / "mcp-witness")
    python_values = f"KORA_BUILD_CONSTRAINT_DIR={constraints.path}\n"
    sdk_values = (
        f"KORA_PI_SDK_STAGE={ordinary}\nKORA_PI_MCP_WITNESS_MANIFEST_SHA256={witness}\n"
    )
    if (
        read_file(scratch.path / "python.env") != python_values.encode()
        or read_file(scratch.path / "sdk.env") != sdk_values.encode()
    ):
        raise SetupFailure("branch outputs")
    return python_values + sdk_values


def branch_environment(
    name: str, scratch: Path, constraints: Path, sdk: Path, developer: str
) -> dict[str, str]:
    branch = scratch / name
    home = branch / "home"
    home.mkdir(parents=True, mode=0o700)
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "CI", "LANG", "RUNNER_TEMP", "RUNNER_TRACKING_ID"}
        or key.startswith("UV_")
    }
    env.update(
        RUNNER_TEMP=str(scratch.parent),
        HOME=str(home),
        TMPDIR=str(branch),
        GITHUB_ENV=str(scratch / f"{name}.env"),
    )
    if name == "python":
        env.update(
            KORA_LAUNCHER_CONSTRAINTS=str(constraints),
            DEVELOPER_DIR=developer,
            UV_PYTHON=sys.executable,
        )
    else:
        env.update(
            KORA_LAUNCHER_SDK=str(sdk),
            PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin",
        )
    return env


def diagnostic(message: str) -> bool:
    try:
        data = f"{message}\n".encode()
        _, ready, _ = select.select([], [2], [], 0)
        return bool(ready) and os.write(2, data) == len(data)
    except OSError:
        return False


def report_acquisition(scratch: Path) -> None:
    try:
        outcome = read_file(scratch / "acquisition", 64)
    except FileNotFoundError:
        return
    if not re.fullmatch(
        rb"(fetch|run) (http [0-9]{3}|transport|timeout|integrity|budget|command|"
        rb"refused|redirect|interrupted|residual|unsettled)",
        outcome,
    ):
        raise SetupFailure("acquisition outcome")
    diagnostic(f"SDK acquisition failed during {outcome.decode('ascii')}")


def signal_group(group: int, number: int) -> bool:
    try:
        os.killpg(group, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        if number:
            diagnostic("Setup group signal refused, checking exit")
    return True


@dataclass
class Branch:
    name: str
    command: tuple[str, ...]
    status: str = "skipped"
    settled: bool = True
    reported: bool = True

    async def run(self, env: dict[str, str], stop: asyncio.Event) -> None:
        if stop.is_set():
            return
        started = time.monotonic()
        self.status = "failure"
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command,
                cwd=REPOSITORY,
                env=env,
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self.settled = False
            completion = asyncio.create_task(process.wait())
            interrupted = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    (completion, interrupted), return_when=asyncio.FIRST_COMPLETED
                )
                if completion.done() and not signal_group(process.pid, 0):
                    self.settled = True
                    if completion.result() == 0:
                        self.status = "success"
                    return
                stop.set()
                if not completion.done():
                    self.status = "cancelled"
                marker = Path(env["TMPDIR"]).parent / "active"
                self.settled = await close_group(
                    process.pid, completion, marker if self.name == "sdk" else None
                )
                if completion.done() and completion.result() > 0:
                    self.status = "failure"
            finally:
                interrupted.cancel()
                await asyncio.gather(interrupted, return_exceptions=True)
        except OSError as error:
            diagnostic(f"{self.name} process error {error.errno}")
        finally:
            if self.status != "success":
                stop.set()
            elapsed = time.monotonic() - started
            self.reported = diagnostic(
                f"{self.name} setup {self.status} in {elapsed:.3f} s"
            )


def nested_active(marker: Path) -> bool:
    try:
        marker.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


async def close_group(
    group: int, completion: asyncio.Task[int], marker: Path | None
) -> bool:
    start = time.monotonic()
    for phase, number in enumerate((signal.SIGTERM, signal.SIGKILL), 1):
        deadline = start + phase * STOP_SECONDS
        if number == signal.SIGKILL and marker is not None:
            while signal_group(group, 0) and nested_active(marker):
                if time.monotonic() >= deadline:
                    return False
                await asyncio.sleep(0.02)
        if not signal_group(group, number):
            break
        while signal_group(group, 0):
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.02)
        else:
            break
    await asyncio.wait(
        (completion,), timeout=max(0, start + 2 * STOP_SECONDS - time.monotonic())
    )
    return completion.done() and not signal_group(group, 0)


def cleanup(roots: list[Root]) -> bool:
    success = True
    for root in roots:
        try:
            root.remove()
        except (OSError, SetupFailure):
            success = False
            diagnostic("Launcher preparation cleanup failed")
    return success


def clean_native_directory(native: Path) -> bool:
    with os.scandir(native) as entries:
        return not any(entry.name.startswith("_native-tmp-") for entry in entries)


async def prepare(
    temporary: Path,
    environment: int,
    outcomes: TextIO,
    stop: asyncio.Event,
    python: Branch,
    sdk: Branch,
    developer: str,
    native: Path = REPOSITORY / "src/kora/sqlite",
) -> bool:
    roots: list[Root] = []
    cleaned = False
    published = False
    transferring = False
    active = False
    native_clean = False
    phase = "allocation"
    try:
        native_clean = clean_native_directory(native)
        if not native_clean:
            return False
        for prefix in ("kora-launcher-", "kora-constraints-", "kora-pi-sdk."):
            roots.append(Root.create(temporary, prefix))
        scratch, constraints, stages = roots
        phase = "preparation"
        branches = (python, sdk)
        configs = [
            branch_environment(
                b.name, scratch.path, constraints.path, stages.path, developer
            )
            for b in branches
        ]
        active = True
        await asyncio.gather(
            *(b.run(env, stop) for b, env in zip(branches, configs, strict=True))
        )
        scratch.check()
        active = not all(b.settled for b in branches) or nested_active(
            scratch.path / "active"
        )
        if active:
            return False
        native_clean = False
        native_clean = clean_native_directory(native)
        if (
            not native_clean
            or stop.is_set()
            or any(b.status != "success" for b in branches)
        ):
            report_acquisition(scratch.path)
            return False
        phase = "validation"
        values = validated_outputs(scratch, constraints, stages).encode()
        phase = "cleanup"
        roots.remove(scratch)
        scratch.remove()
        phase = "publication"
        if stop.is_set():
            return False
        cleaned = True
        transferring = True
        if os.write(environment, values) != len(values):
            raise SetupFailure("incomplete handoff")
        published = True
        return not stop.is_set()
    except (OSError, SetupFailure, ValueError):
        diagnostic(f"Launcher setup failed during {phase}")
        return False
    finally:
        if not transferring:
            cleaned = (
                not active and cleanup(roots) and native_clean and phase != "cleanup"
            )
        cleanup_status = "success" if cleaned else "failure"
        handoff_status = "success" if published else "failure"
        outcomes.write(
            f"python={python.status}\nsdk={sdk.status}\n"
            f"cleanup={cleanup_status}\nhandoff={handoff_status}\n"
        )
        lost = int(not python.reported) + int(not sdk.reported)
        diagnostic(
            f"Setup cleanup {cleanup_status}, handoff {handoff_status}, "
            f"branch diagnostics lost {lost}"
        )


async def main(python: Branch, sdk: Branch) -> int:
    temporary = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    if (
        temporary == REPOSITORY
        or REPOSITORY in temporary.parents
        or not str(temporary).isprintable()
        or temporary.stat().st_uid != os.getuid()
        or Path(sys.executable).resolve().is_relative_to(REPOSITORY)
    ):
        return 1
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def interrupt(number: int, frame: object) -> None:
        stop.set()
        loop.call_soon_threadsafe(stop.set)

    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, interrupt)
    with (
        Path(os.environ["GITHUB_ENV"]).open("ab", buffering=0) as environment,
        Path(os.environ["GITHUB_OUTPUT"]).open("a") as outcomes,
    ):
        passed = await prepare(
            temporary,
            environment.fileno(),
            outcomes,
            stop,
            python,
            sdk,
            os.environ["KORA_LAUNCHER_DEVELOPER"],
        )
    return 0 if passed and not stop.is_set() else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(Branch("python", PYTHON), Branch("sdk", SDK))))
