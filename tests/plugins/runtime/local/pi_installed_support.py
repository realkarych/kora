import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from kora.conformance.capture import Capture
from kora.executor.digests import object_digest
from kora.ir import ErrorClass
from kora.ir.json import JsonObject, parse_json_object
from kora.plugins.harness.pi.deployment import MODEL
from kora.plugins.harness.pi.installation import PiInstallation
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.runtime.local.channel import workload_digest
from kora.plugins.runtime.local.completed import recorded_exited
from kora.plugins.runtime.local.installation import InstallationConfiguration
from kora.plugins.runtime.local.installed_pi import InstalledPi
from kora.plugins.runtime.local.production import production_sources
from kora.plugins.runtime.local.workload_session import Completion
from kora.plugins.secrets.file import (
    FileSecretsConfiguration,
    FileSecretsProvider,
    ReadRefusal,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.runtime import SessionResultObservation
from kora.protocols.secret_value import SecretValue
from kora.protocols.time import SystemClock
from kora.runner.channels import BoundedChannel
from kora.runner.filesystem import DirectoryAnchor, FilesystemError
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import kernel_source
from kora.runner.registry import Running, Starting
from tests.cli.test_doctor import statuses, url_text
from tests.cli.test_doctor_harness import fixture_doctor
from tests.plugins.harness.claude.scripted_model import end_stream, tool_stream
from tests.plugins.runtime.local.test_agent_credentials import key_file
from tests.plugins.runtime.local.test_agent_session import (
    agent_fields,
    agent_runtime,
    agent_session,
    detached_workload,
    sealed,
    start_detached_agent,
)
from tests.plugins.runtime.local.test_command import attempt_directory
from tests.plugins.runtime.local.test_command_observation import SUBMITTER, unless_busy
from tests.plugins.runtime.local.test_production_sources import CLAUDE, file_sections
from tests.runner.agent_support import execution
from tests.support.databases import copy_sqlite_template
from tests.support.local_peers import until
from tests.support.local_runners import short_directory, submitted

PROMPT = 'Classify "café" and 漢字.\n{{literal}}'
APPEND = "Use only the provided files."
KEY = "pi-disposable-credential-1958"
NO_REQUEST = ("foreign", "missing", "candidate", "harness_home")


def configure(root: Path, kit: PiInstallation, case: str = "success") -> JsonObject:
    darwin = sys.platform == "darwin"
    if case == "platform":
        darwin = not darwin
    section: JsonObject = {
        "installation": {
            "root": str(kit.root),
            "platform": "darwin-arm64" if darwin else "linux-x64",
            "manifest_sha256": "0" * 64 if case == "pin" else kit.manifest_digest,
        },
        "credentials": {"ANTHROPIC_API_KEY": "secret://file/ANTHROPIC_PI"},
    }
    configuration = root / "runner.json"
    configuration.write_text(
        json.dumps(
            {
                "format": "kora.runner/1",
                "harness": {"pi": section, "claude": CLAUDE},
                "policy": {"allow_deny": {}},
                "secrets": file_sections(root),
            }
        )
    )
    configuration.chmod(0o600)
    return section


def inputs(limit: int | None, *, deny_bash: bool = False) -> dict[str, object]:
    fields = agent_fields("pi")
    deny = ("Bash(touch *)",) if deny_bash else ("Write(blocked.txt)",)
    request = execution(deny, harness="pi")
    fields.update(
        execution_request=request,
        execution_request_digest=object_digest(request),
        resolved_config={
            "harness": "pi",
            "prompt": PROMPT,
            "system_prompt_append": APPEND,
            "model": MODEL,
            "permission_mode": "dont_ask",
            "workspace": {"repo": "local"},
        },
        limits={"stall_after_us": "90000000", "max_events": limit},
        session_spec={
            "harness": "pi",
            "adapter_version": PI_SUITE_VERSION,
            "prompt": PROMPT,
            "options": {"max_events": limit, "append": APPEND},
            "files": [],
            "resume_handle": None,
            "price_table_id": "test-prices",
            "price_table": {},
        },
    )
    return fields


def replies(case: str) -> tuple[bytes, ...]:
    terminal = end_stream(MODEL).replace(b'"done"', b'"{\\"ok\\":true}"')
    if case.startswith("http-"):
        return (b"private provider error text",)
    if case == "shell-closed":
        command = 'echo "$$" > owned-pid && exec /bin/sleep 60'
        return (tool_stream(MODEL, "bash", {"command": command}),)
    if case in ("invalid", "timeout"):
        return (tool_stream(MODEL, "bash", {"command": "touch blocked.txt"}),)
    if case == "bash-denied":
        return tool_stream(MODEL, "bash", {"command": "touch blocked.txt"}), terminal
    if case == "mismatch":
        return (end_stream("other-model"),)
    if case in ("limit", "error"):
        return (
            tool_stream(
                MODEL, "write", {"path": "blocked.txt", "content": "forbidden"}
            ),
        )
    return (
        tool_stream(MODEL, "write", {"path": "note.txt", "content": "before"}, 0),
        tool_stream(MODEL, "read", {"path": "note.txt"}, 1),
        tool_stream(
            MODEL,
            "edit",
            {"path": "note.txt", "edits": [{"oldText": "before", "newText": "after"}]},
            2,
        ),
        tool_stream(MODEL, "bash", {"command": "printf shell-ok"}, 3),
        tool_stream(MODEL, "write", {"path": "blocked.txt", "content": "forbidden"}, 4),
        terminal,
    )


async def installed_session(
    kit: PiInstallation, tmp: Path, capture: Capture, case: str
) -> None:
    reader = NativeIdentityReader()
    me = reader.read(os.getpid()).process
    assert me is not None
    with (
        short_directory() as base,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        path = str(base / "peer")
        listener.bind(path)
        listener.listen()
        listener.setblocking(False)
        runner = (
            sys.executable,
            "-I",
            str(Path(__file__).with_name("pi_qualification_runner.py")),
            path,
            me.identity.model_dump_json(),
            case,
        )
        async with agent_runtime(tmp, capture, runner) as (runtime, ctx, root):
            deployment = configure(root, kit)
            key = key_file(root, KEY).rename(root / "credentials" / "ANTHROPIC_PI")
            if case == "missing":
                key.unlink()
            work = submitted(
                runtime,
                "attempt-1",
                **inputs(
                    1 if case == "limit" else None, deny_bash=case == "bash-denied"
                ),
            )
            handle = await runtime.submit(work, ctx)
            running = await runtime.entry(runtime.key_of(handle, ctx))
            assert isinstance(running, Running)
            attempt = attempt_directory(root, runtime, "attempt-1")
            candidate = attempt / "candidate"
            requests: list[JsonObject] = []
            original = None
            cutoff = ctx.clock.monotonic_ns() + 30_000_000_000

            await unless_busy(lambda: runtime.start(handle, ctx))
            connection, _ = await asyncio.wait_for(
                asyncio.get_running_loop().sock_accept(listener), 10
            )
            with connection:
                peer = kernel_source(reader)
                assert peer.attest(connection, peer.stamp()) == running.runner
                channel = BoundedChannel(connection, ctx.clock)
                claim = await channel.read_frame(cutoff)
                fields = parse_json_object(json.loads(claim))
                entry = Starting.model_validate(fields["entry"])
                assert entry.workload_digest == workload_digest(work)
                assert entry.submitter == running.submitter
                assert fields["deployment"] == deployment
                assert fields["supervisor"] == running.runner.model_dump(mode="json")
                registry = DirectoryAnchor.open_path(root / "registry")
                try:
                    assert fields["registry"] == registry.identity.model_dump(
                        mode="json"
                    )
                finally:
                    registry.close()
                receipt = hashlib.sha256(claim).digest()
                if case == "foreign":
                    receipt = hashlib.sha256(claim + b"foreign").digest()
                if case in ("candidate", "harness_home"):
                    placed = (
                        candidate if case == "candidate" else attempt / "harness" / case
                    )
                    placed.rename(placed.with_name("moved"))
                    placed.mkdir(mode=0o700)
                await channel.write_frame(receipt, cutoff)
                for reply in () if case in NO_REQUEST else replies(case):
                    frame = await channel.read_frame(cutoff)
                    requests.append(parse_json_object(json.loads(frame[32:])))
                    if case == "closed":
                        connection.shutdown(socket.SHUT_RDWR)
                        break
                    if case == "replay":
                        await channel.write_frame(receipt + reply, cutoff)
                        break
                    status = case[5:] if case.startswith("http-") else "200"
                    await channel.write_frame(
                        frame[:32] + status.encode() + b"\n" + reply, cutoff
                    )
                if case == "shell-closed":
                    marker = candidate / "owned-pid"
                    await until(lambda: marker.exists() and marker.stat().st_size > 0)
                    original = reader.read(int(marker.read_text())).process
                    assert original is not None
                    connection.shutdown(socket.SHUT_RDWR)
                live = await asyncio.wait_for(sealed(runtime, handle, ctx), 30)
                if case == "shell-closed":
                    assert original is not None
                    assert recorded_exited(reader, original.identity)
            await unless_busy(lambda: runtime.quiescence(handle, ctx))
            await until(lambda: recorded_exited(reader, running.runner))
            saved = await runtime.session_observation(handle, ctx)

            assert live == saved
            assert isinstance(saved, SessionResultObservation)
            result = saved.result
            assert result.harness == "pi"
            assert result.installed_version == PI_SUITE_VERSION
            if case in NO_REQUEST:
                assert not requests
            else:
                assert requests[0]["messages"] == [
                    {"role": "user", "content": [{"type": "text", "text": PROMPT}]}
                ]
                assert APPEND in str(requests[0]["system"])
                tools = requests[0]["tools"]
                assert isinstance(tools, list)
                assert [tool["name"] for tool in tools if isinstance(tool, dict)] == [
                    "read",
                    "edit",
                    "write",
                    "bash",
                ]
                assert all(request["model"] == MODEL for request in requests)
            assert KEY not in str(requests)
            assert not (candidate / "blocked.txt").exists()
            if case == "bash-denied":
                assert "Shell tool denied by policy." in str(requests[1])
                assert result.output is not None
                assert result.output.value == {"ok": True}
                assert result.denials.total == 1
                assert result.denials.items[0].tool == "Bash"
            elif case == "success":
                assert (candidate / "note.txt").read_text() == "after"
                history = requests[4]["messages"]
                assert isinstance(history, list)
                assert "shell-ok" in str(history[-1])
                assert result.error_class is None
                assert result.output is not None
                assert result.output.value == {"ok": True}
                assert result.denials.total == 1
                assert result.denials.items[0].pattern is not None
                assert result.billing_class == "api_key"
                assert result.usage[0].input_tokens == 52
                assert result.turns == 6
            else:
                assert result.output is None
                expected = {
                    "limit": ErrorClass.EVENTS_EXHAUSTED,
                    "http-429": ErrorClass.PROVIDER_LIMITED,
                    "http-401": ErrorClass.CONFIG_ERROR,
                    "missing": ErrorClass.CONFIG_ERROR,
                    "candidate": ErrorClass.CONFIG_ERROR,
                    "harness_home": ErrorClass.CONFIG_ERROR,
                    "timeout": ErrorClass.INFRASTRUCTURE,
                    "error": ErrorClass.CONFIG_ERROR,
                }
                assert result.error_class is expected.get(
                    case, ErrorClass.HARNESS_ERROR
                )
                if case.startswith("http-"):
                    assert result.api_error_status == int(case[5:])
                    journal = (attempt / "journal.jsonl").read_bytes()
                    assert journal.count(b'"kind":"provider_limited"') == int(
                        case == "http-429"
                    )
                    assert b"private provider error text" not in journal
                if case in ("timeout", "error", "invalid"):
                    assert result.denials.total == 1
                    denial = result.denials.items[0]
                    assert denial.pattern is None
                    if case == "invalid":
                        assert denial.code == "request_invalid"
                        assert denial.source == "policy"
                    else:
                        assert denial.code == f"policy_{case}"
                        assert denial.source == "harness"
                if case in ("candidate", "harness_home", "foreign"):
                    assert all(
                        b"secrets.file.resolved" not in log.read_bytes()
                        for log in root.rglob("runner.log")
                    )
            assert not (attempt / "harness").exists()
            assert not (attempt / "control" / "launch").exists()
            assert all(
                KEY.encode() not in item.read_bytes()
                for item in root.rglob("*")
                if item.is_file() and item != key
            )
            await runtime.release(handle, ctx)
            assert not attempt.exists()


def doctor(kit: PiInstallation, tmp: Path, sqlite_template: Path, case: str) -> None:
    root = (tmp / "state").resolve()
    root.mkdir(mode=0o700)
    configure(root, kit, case)
    url = url_text(copy_sqlite_template(sqlite_template, tmp / "db").url)

    result = fixture_doctor(Path(sys.executable), root, url)
    plain = subprocess.run(
        [sys.executable, "-I", "-m", "kora", "doctor", "--state-root", str(root)],
        env={"KORA_DATABASE_URL": url, "KORA_LOG_LEVEL": "DEBUG"},
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )

    checks = statuses(json.loads(result.stdout))
    assert checks["harness:claude"] == ("passed", None)
    assert not (root / "credentials").exists()
    assert "secrets.file." not in result.stderr + plain.stderr
    if case == "success":
        assert result.code == plain.returncode == 0
        assert checks["harness:pi"] == ("passed", None)
        assert f"harness pi passed {PI_SUITE_VERSION}" in plain.stdout
    else:
        assert result.code == plain.returncode == 1
        assert checks["harness:pi"] == ("failed", "integrity_error")
        assert "harness pi failed" in plain.stdout


async def production_refusal(kit: PiInstallation, tmp: Path, capture: Capture) -> None:
    async with agent_runtime(tmp, capture, None) as (runtime, ctx, root):
        configure(root, kit, "pin")
        work = submitted(runtime, "attempt-1", **inputs(None))
        handle = await runtime.submit(work, ctx)
        running = await runtime.entry(runtime.key_of(handle, ctx))
        assert isinstance(running, Running)
        reader = NativeIdentityReader()

        await unless_busy(lambda: runtime.start(handle, ctx))
        live = await sealed(runtime, handle, ctx)
        await unless_busy(lambda: runtime.quiescence(handle, ctx))
        await until(lambda: recorded_exited(reader, running.runner))
        saved = await runtime.session_observation(handle, ctx)
        await runtime.release(handle, ctx)

        assert live == saved
        assert isinstance(saved, SessionResultObservation)
        assert saved.result.error_class is ErrorClass.INTEGRITY_ERROR
        assert saved.result.output is None
        assert not (root / "credentials").exists()


class HeldRead(FileSecretsProvider):
    def __init__(self, section: JsonObject, case: str) -> None:
        super().__init__(FileSecretsConfiguration.model_validate(section))
        self.case = case
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.resume = threading.Event()
        self.finished = asyncio.Event()
        self.current: Callable[[], bool] | None = None
        self.read_value = False

    def hold(self) -> None:
        self.loop.call_soon_threadsafe(self.entered.set)
        assert self.resume.wait(30)

    def _read(self, name: str, current: Callable[[], bool]) -> str | ReadRefusal | None:
        if self.case in ("queued", "moved"):
            self.hold()
        value = super()._read(name, current)
        self.read_value = isinstance(value, str)
        if self.case == "entered":
            self.hold()
        return value

    async def resolve_guarded(
        self, reference: str, ctx: ProtocolContext, current: Callable[[], bool]
    ) -> SecretValue:
        self.current = current
        try:
            key = await super().resolve_guarded(reference, ctx, current)
            if self.case == "admitted":
                await asyncio.to_thread(self.hold)
            return key
        finally:
            self.finished.set()


async def stop_during_read(
    kit: PiInstallation, tmp: Path, capture: Capture, case: str
) -> None:
    section = configure(tmp, kit)
    key_file(tmp, "sk-ant-oat-" + KEY).rename(tmp / "credentials" / "ANTHROPIC_PI")
    config = InstallationConfiguration(
        {"pi": section}, {"allow_deny": {}}, file_sections(tmp)
    )
    sources = production_sources(capture.diagnostics, config)
    assert sources.pi is not None
    held = HeldRead(file_sections(tmp)["file"], case)
    cancellation_sent = asyncio.Event()

    class ObservedStop(InstalledPi):
        def stop(self) -> None:
            super().stop()
            self.loop.call_soon(cancellation_sent.set)

    sources = replace(
        sources, pi=replace(sources.pi, provider=held, adapter=ObservedStop)
    )
    work = detached_workload(inputs(None))
    async with agent_session(tmp, capture, sources, SystemClock()) as (owner, attempt):
        owner.accept(SUBMITTER, None, work)
        await unless_busy(
            lambda: asyncio.to_thread(
                owner.supervise, SUBMITTER, False, work, lambda: None
            )
        )
        await asyncio.wait_for(held.entered.wait(), 30)
        assert held.current is not None
        assert held.current()

        if case == "moved":
            candidate = attempt / "candidate"
            candidate.rename(attempt / "moved")
            candidate.mkdir(mode=0o700)
            try:
                observed = await asyncio.to_thread(held.current)
            finally:
                held.resume.set()
            await asyncio.wait_for(held.finished.wait(), 10)
            await until(lambda: owner.result_reference() is not None)
            await owner.stop()
            records = capture.finish()

            assert not held.read_value
            assert not observed
            assert not any(r.get("event") == "secrets.file.resolved" for r in records)
            assert not (attempt / "harness").exists()
            return
        stopping = asyncio.create_task(owner.stop())
        try:
            await asyncio.wait_for(cancellation_sent.wait(), 10)
            assert not held.current()
            retained = not stopping.done() and not held.finished.is_set()
            placed = (attempt / "harness" / "harness_home").is_dir()
        finally:
            held.resume.set()
            await asyncio.wait_for(stopping, 15)

        assert retained
        assert placed
        assert held.finished.is_set()
        assert owner.result_reference() is None
        assert not (attempt / "harness").exists()
        assert not (attempt / "control" / "launch").exists()
        records = capture.finish()
        assert KEY not in str(records)
        assert held.read_value == (case in ("entered", "admitted"))
        assert any(r.get("event") == "secrets.file.resolved" for r in records) == (
            case == "admitted"
        )


async def retry_closure(
    kit: PiInstallation, tmp: Path, capture: Capture, blocked: bool
) -> None:
    attempts: list[InstalledPi] = []
    held = asyncio.Event()
    release = asyncio.Event()

    class RetainedPi(InstalledPi):
        async def settle(self, natural: bool) -> bool:
            attempts.append(self)
            if len(attempts) <= 2:
                return False
            held.set()
            await release.wait()
            return await super().settle(natural)

    config = InstallationConfiguration(
        {"pi": configure(tmp, kit)}, {"allow_deny": {}}, file_sections(tmp)
    )
    sources = production_sources(capture.diagnostics, config)
    assert sources.pi is not None
    sources = replace(sources, pi=replace(sources.pi, adapter=RetainedPi))
    work = detached_workload(inputs(None))
    failure = (FilesystemError, "launch_cleanup_incomplete") if blocked else None
    async with agent_session(
        tmp, capture, sources, SystemClock(), stop_error=failure
    ) as (owner, attempt):
        await start_detached_agent(owner, work)
        await until(lambda: owner.completion() is Completion.UNRESOLVED)
        await asyncio.wait_for(held.wait(), 10)
        saved = owner.session_observation(SUBMITTER)
        barrier = attempt / "control" / "launch" / "blocked"
        if blocked:
            barrier.mkdir(mode=0o700)
            barrier.chmod(0)
        try:
            pending = owner.status()
            unresolved = owner.completion()
            release.set()
            await until(lambda: owner.completion() is Completion.COMPLETE)
            after = owner.session_observation(SUBMITTER)

            assert pending == ("running", "execution", None)
            assert unresolved is Completion.UNRESOLVED
            assert saved == after
            assert len(attempts) == 3
            assert all(runtime is attempts[0] for runtime in attempts)
            assert owner.status()[0] == "exited"
            assert not (attempt / "harness").exists()
            assert barrier.exists() == blocked
            assert (attempt / "journal.jsonl").read_bytes().count(
                b'"runner.session_result"'
            ) == 1
        finally:
            release.set()
            if blocked:
                barrier.chmod(0o700)
