import asyncio
import json
import math
import os
import signal
import socket
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import Self, cast

import pytest

from kora.cli.conformance import CommandResult
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_KEY,
    PI_TEXT_ATTEMPTS,
    PI_TEXT_FIXTURES,
    PiReadInputs,
)
from kora.protocols.identity_records import ProcessIdentity
from kora.protocols.lifetime import (
    CleanupOutcome,
    OriginalOutcome,
    ProcessRegistration,
)
from kora.runner.filesystem import DirectoryAnchor, FileIdentity
from kora.runner.identity import NativeIdentityReader
from tests.plugins.runtime.local.pi_fixture_observation import FixtureObservation
from tests.plugins.runtime.local.pi_native_support import (
    ModelPeer,
    receive_staged_pi_report,
)
from tests.plugins.runtime.local.pi_native_support import (
    stage_path as stage_path,
)
from tests.plugins.runtime.local.pi_sequence_failure import (
    SEQUENCE_MODES,
    SequenceFailureAttempt,
    SequenceFailureRecord,
)
from tests.plugins.runtime.local.test_scoped_shell import (
    assert_gone,
)
from tests.support.configured_conformance import (
    installed_conformance as installed_conformance,
)
from tests.support.provider_tooling import InstalledTooling


def remaining_ms(timer: asyncio.Timeout) -> int | None:
    deadline = timer.when()
    if deadline is None:
        return None
    try:
        remaining = (deadline - asyncio.get_running_loop().time()) * 1000
    except (OSError, RuntimeError):
        return None
    if not math.isfinite(remaining):
        return None
    return max(-999999, min(999999, math.floor(remaining)))


def exit_state(code: int | None) -> str:
    if code is None:
        return "unseen"
    if code < 0:
        return "signal"
    return "nonzero" if code else "zero"


def eof_state(reader: asyncio.StreamReader | None) -> str:
    return "?" if reader is None else str(int(reader.at_eof()))


@dataclass(slots=True)
class HandoffDeadline:
    mode: str
    wait_ms: int | None = None
    done_ms: int | None = None
    saw_wait: bool = False
    first_fixture_ms: int | None = None
    first_model_ms: int | None = None
    pending: tuple[asyncio.CancelledError, str] | None = None
    fixture: FixtureObservation | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        pending, self.pending = self.pending, None
        if (
            pending is not None
            and isinstance(error, TimeoutError)
            and error.__cause__ is pending[0]
        ):
            try:
                error.add_note(pending[1])
            except TypeError:
                return

    def first_fixture(self, timer: asyncio.Timeout) -> None:
        if self.mode == "success":
            self.first_fixture_ms = remaining_ms(timer)

    def model_request(self, timer: asyncio.Timeout, index: int) -> None:
        if index == 0:
            self.first_model_ms = remaining_ms(timer)

    def with_progress(self, note: str) -> str:
        fixture = self.first_fixture_ms
        model = self.first_model_ms
        if (
            fixture is None
            or model is None
            or not 0 <= fixture <= 55_000
            or not 0 <= model <= 55_000
        ):
            return note
        extended = f"{note} f={fixture // 100} m={model // 100}"
        return extended if len(extended) <= 96 else note

    def waiting(self, timer: asyncio.Timeout) -> None:
        if self.mode == "success" and not self.saw_wait:
            self.saw_wait = True
            self.wait_ms = remaining_ms(timer)

    def complete(self, timer: asyncio.Timeout) -> None:
        if self.mode == "success" and self.done_ms is None:
            self.done_ms = remaining_ms(timer)

    @contextmanager
    def join(
        self,
        timer: asyncio.Timeout,
        process: asyncio.subprocess.Process,
        finished: asyncio.Task[tuple[bytes, bytes]],
    ) -> Generator[None]:
        if self.mode != "success" or self.wait_ms is None or self.done_ms is None:
            yield
            return
        join_ms = remaining_ms(timer)
        try:
            yield
        except asyncio.CancelledError as cancelled:
            if timer.expired() and join_ms is not None:
                try:
                    state = "pending"
                    if finished.done():
                        state = "cancelled" if finished.cancelled() else "done"
                    note = (
                        f"pi55ms wait={self.wait_ms} done={self.done_ms} "
                        f"join={join_ms} exit={exit_state(process.returncode)} "
                        f"task={state} out={eof_state(process.stdout)} "
                        f"err={eof_state(process.stderr)}"
                    )
                    if note.isascii() and len(note) <= 96:
                        if self.fixture is not None:
                            note = self.fixture.annotate(note, limit=96)
                        self.pending = (cancelled, self.with_progress(note))
                except (OSError, RuntimeError, ValueError):
                    self.pending = None
            raise


async def pi_sequence_report(
    listener: socket.socket, finished: asyncio.Task[tuple[bytes, bytes]]
) -> tuple[socket.socket, JsonObject]:
    endpoint, payload = await receive_staged_pi_report(listener, finished)
    if payload == b"complete\n":
        return endpoint, {"complete": True}
    decoded = decode_strict_json(payload, 8192, 12)
    assert isinstance(decoded, dict)
    return endpoint, decoded


@dataclass(slots=True)
class SecondSession:
    fixture_pid: int
    root: Path
    previous_runner: ProcessIdentity
    previous_sdk: ProcessRegistration
    fixture: socket.socket | None = None
    sdk: ProcessRegistration | None = None
    completed: bool = False

    async def receive(
        self,
        endpoint: socket.socket,
        payload: bytes,
        timer: asyncio.Timeout,
        deadline: HandoffDeadline,
    ) -> None:
        loop = asyncio.get_running_loop()
        if payload == b"complete\n":
            assert not self.completed
            deadline.complete(timer)
            await loop.sock_sendall(endpoint, b"a")
            self.completed = True
        else:
            report = decode_strict_json(payload, 8192, 12)
            assert isinstance(report, dict)
            if "fixture" in report:
                assert self.fixture is None
                assert set(report) == {"fixture", "attempt", "root", "runner"}
                assert report["fixture"] == self.fixture_pid
                assert report["attempt"] == PI_TEXT_ATTEMPTS[1]
                assert report["root"] == str(self.root)
                assert isinstance(report["runner"], int)
                assert report["runner"] != self.previous_runner.pid
                assert_gone(self.previous_runner)
                self.fixture = endpoint
            else:
                assert self.sdk is None
                assert set(report) == {"confirmed", "sdk"}
                assert report["confirmed"] == PI_TEXT_ATTEMPTS[1]
                sdk = ProcessRegistration.model_validate(report["sdk"])
                assert sdk.process != self.previous_sdk.process
                assert (
                    sdk.acquisition_operation_id
                    != self.previous_sdk.acquisition_operation_id
                )
                self.sdk = sdk
        if self.fixture is not None and self.completed and self.sdk is not None:
            await loop.sock_sendall(self.fixture, b"a")


async def observe_pi_sequence(
    reports: socket.socket,
    process: asyncio.subprocess.Process,
    finished: asyncio.Task[tuple[bytes, bytes]],
    response: asyncio.Event,
    received: asyncio.Event,
    mode: str,
    timer: asyncio.Timeout,
    deadline: HandoffDeadline,
) -> tuple[Path, Path | None, tuple[ProcessRegistration, ...]]:
    loop = asyncio.get_running_loop()
    reader = NativeIdentityReader()
    endpoint, first = await pi_sequence_report(reports, finished)
    with endpoint:
        deadline.first_fixture(timer)
        assert first["attempt"] == PI_TEXT_ATTEMPTS[0]
        runner = first["runner"]
        assert isinstance(runner, int)
        original = reader.read(runner).process
        assert original is not None
        root_value = first["root"]
        assert isinstance(root_value, str)
        root = Path(root_value)
        await received.wait()
        if mode == "repeat":
            response.set()
            first_complete, body = await pi_sequence_report(reports, finished)
            with first_complete:
                assert body == {"complete": True}
                await loop.sock_sendall(first_complete, b"a")
        await loop.sock_sendall(endpoint, b"a")
        if mode == "repeat":
            return root, None, ()

    originals: list[ProcessRegistration] = []
    with ExitStack() as resources:
        if mode in ("success", "stop", "scoped_stop", "publication_stop"):
            response.set()
            held: socket.socket | None = None
            waiting: JsonObject | None = None
            while held is None or waiting is None:
                endpoint, report = await pi_sequence_report(reports, finished)
                resources.enter_context(endpoint)
                if "waiting" in report:
                    deadline.waiting(timer)
                    if report["fenced"] is True:
                        waiting = report
                else:
                    assert report == {"complete": True}
                    held = endpoint
            assert waiting["runner"] == runner
            running = reader.read(runner).process
            assert running is not None
            assert running.identity == original.identity
            originals.append(ProcessRegistration.model_validate(waiting["sdk"]))
            next_value = waiting["next"]
            assert isinstance(next_value, str)
            next_root = root.parent / next_value
            assert root != next_root
            if mode == "stop":
                process.terminate()
            if mode in ("stop", "scoped_stop"):
                stopped, report = await pi_sequence_report(reports, finished)
                with stopped:
                    assert report == {"staged_stop": True}
            await loop.sock_sendall(held, b"a")
            if mode == "publication_stop":
                stopped, report = await pi_sequence_report(reports, finished)
                with stopped:
                    assert report == {"publication_stop": True}
        else:
            endpoint, waiting = await pi_sequence_report(reports, finished)
            with endpoint:
                assert waiting["fenced"] is False
                assert waiting["waiting"] == PI_TEXT_ATTEMPTS[1]
                assert waiting["runner"] == runner
                running = reader.read(runner).process
                assert running is not None
                assert running.identity == original.identity
                sdk = ProcessRegistration.model_validate(waiting["sdk"])
                originals.append(sdk)
                next_value = waiting["next"]
                assert isinstance(next_value, str)
                next_root = root.parent / next_value
                os.kill(runner, signal.SIGKILL)
            response.set()

        if mode == "success":
            fixture_pid = first["fixture"]
            assert isinstance(fixture_pid, int)
            second = SecondSession(
                fixture_pid, next_root, original.identity, originals[0]
            )
            for _ in range(3):
                endpoint, payload = await receive_staged_pi_report(reports, finished)
                resources.enter_context(endpoint)
                await second.receive(endpoint, payload, timer, deadline)
            assert second.fixture is not None
            assert second.completed
            assert second.sdk is not None
            originals.append(second.sdk)
    return root, next_root, tuple(originals)


@pytest.fixture(scope="module")
def sequence_failure_attempt() -> SequenceFailureAttempt:
    return SequenceFailureAttempt()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", SEQUENCE_MODES)
async def test_installed_pi_sequence_admits_after_original_settlement(
    installed_conformance: InstalledTooling,
    stage_path: Path,
    mode: str,
    sequence_failure_attempt: SequenceFailureAttempt,
) -> None:
    with (
        SequenceFailureRecord(mode, sequence_failure_attempt),
        TemporaryDirectory(prefix="kora-pi-seq-", dir="/tmp") as temporary,
    ):
        workspace = Path(temporary).resolve()
        home = workspace / "home"
        home.mkdir(mode=0o700)
        config = workspace / "config.json"
        config.write_text('{"prefix":"installed-"}')
        data = workspace / "data.json"
        feedback = workspace / "feedback"
        response = asyncio.Event()
        model = ModelPeer(response_gate=response, key=PI_READ_KEY)
        reader = NativeIdentityReader()
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reports,
            FixtureObservation(feedback, mode) as fixture_observation,
            HandoffDeadline(mode, fixture=fixture_observation) as deadline,
        ):
            fixture_data = fixture_observation.fixture_data()
            if mode == "repeat":
                fixture_data["mode"] = mode
            data.write_text(json.dumps(fixture_data))
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            _, port = cast(tuple[str, int], listener.getsockname())
            server = await asyncio.start_server(
                model.accept, sock=listener.dup(), limit=16384
            )
            reports.bind(str(feedback))
            reports.listen()
            reports.setblocking(False)
            listening = os.fstat(listener.fileno())
            outside = reader.read(os.getpid()).process
            assert outside is not None
            feedback_entry = feedback.lstat()
            stage = DirectoryAnchor.open_path(stage_path)
            try:
                inputs = PiReadInputs(
                    installation=str(stage_path),
                    identity=stage.identity,
                    manifest=(stage_path.parent / "ordinary-manifest.sha256")
                    .read_text()
                    .strip(),
                    port=port,
                    feedback=str(feedback),
                    feedback_identity=FileIdentity(
                        name=feedback.name,
                        device=feedback_entry.st_dev,
                        inode=feedback_entry.st_ino,
                        owner_uid=feedback_entry.st_uid,
                    ),
                    feedback_owner=outside.identity,
                )
            finally:
                stage.close()
            environment = installed_conformance.environment({"HOME": str(home)})
            if mode == "ordinary":
                argv = installed_conformance.command(
                    "conformance",
                    "harness",
                    "launching",
                    "--fixtures",
                    PI_TEXT_FIXTURES,
                    "--config",
                    str(config),
                    "--fixture-data",
                    str(data),
                    "--harness-output-profile",
                    "terminal-text",
                )
                pass_fds: tuple[int, ...] = ()
            else:
                command = {
                    "scoped_stop": "ScopedStopCommand",
                    "publication_stop": "PublicationStopCommand",
                }.get(mode)
                program = (
                    (
                        "-c",
                        "from kora_tooling_fixture.pi_lifetime_sequence_parent import "
                        f"main, {command}\n"
                        "raise SystemExit("
                        f"main({command}, pi_text_sequence=True))",
                    )
                    if command is not None
                    else ("-m", "kora_tooling_fixture.pi_lifetime_sequence_parent")
                )
                argv = (
                    str(installed_conformance.python),
                    "-I",
                    *program,
                    json.dumps(
                        {
                            "inputs": inputs.model_dump(mode="json"),
                            "descriptor": listener.fileno(),
                            "listener": (
                                listening.st_dev,
                                listening.st_ino,
                                listening.st_uid,
                            ),
                        }
                    ),
                    str(config),
                    str(data),
                )
                pass_fds = (listener.fileno(),)
            async with server, asyncio.timeout(55) as timer:
                fixture_observation.cutoff = timer.when()
                if mode == "success":
                    model.observe_request = partial(deadline.model_request, timer)
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    env=environment,
                    pass_fds=pass_fds,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                finished = asyncio.create_task(process.communicate())
                try:
                    observation = None
                    if mode != "ordinary":
                        observation = await observe_pi_sequence(
                            reports,
                            process,
                            finished,
                            response,
                            model.received,
                            mode,
                            timer,
                            deadline,
                        )
                    with deadline.join(timer, process, finished):
                        stdout, stderr = await asyncio.shield(finished)
                    result = CommandResult.model_validate_json(stdout)
                    assert result.cleanup is not None
                    assert PI_READ_KEY.encode() not in stdout + stderr
                    if mode == "success":
                        assert observation is not None
                        root, next_root, originals = observation
                        assert next_root is not None
                        assert process.returncode == 0, (stdout, stderr)
                        assert (result.completed, result.expected) == (10, 10)
                        assert result.cleanup.state is CleanupOutcome.CLOSED
                        assert not root.exists()
                        assert not next_root.exists()
                        assert len(originals) == 2
                        for native in originals:
                            assert reader.read(native.process.pid).process is None
                        assert [
                            request.document["messages"] for request in model.requests
                        ] == [
                            [
                                {
                                    "role": "user",
                                    "content": [{"type": "text", "text": attempt}],
                                }
                            ]
                            for attempt in PI_TEXT_ATTEMPTS
                        ]
                        assert all(
                            not request.document.get("tools")
                            for request in model.requests
                        )
                    else:
                        assert process.returncode != 0, (stdout, stderr)
                        assert len(model.requests) <= (0 if mode == "ordinary" else 1)
                        if mode == "unknown":
                            assert observation is not None
                            root = observation[0]
                            assert result.cleanup.state is CleanupOutcome.UNKNOWN
                            assert root.is_dir()
                        if mode in ("stop", "scoped_stop", "publication_stop"):
                            assert observation is not None
                            root, next_root, _ = observation
                            assert next_root is not None
                            assert result.outcome is (
                                OriginalOutcome.CANCELLED
                                if mode == "stop"
                                else OriginalOutcome.FAILED
                            )
                            assert result.cleanup.state is CleanupOutcome.CLOSED
                            assert not root.exists()
                            assert not next_root.exists()
                finally:
                    model.observe_request = None
                    fixture_observation.stop()
                    response.set()
                    if process.returncode is None:
                        process.terminate()
                    await asyncio.wait_for(asyncio.shield(finished), 18)
                    await asyncio.gather(*model.tasks)
