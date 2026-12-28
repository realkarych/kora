import asyncio
import os
import sqlite3
from collections.abc import Generator
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.engine.custom_steps import (
    InstalledStep,
    StepBinding,
    StepLimits,
    StepRegistry,
    StepSecrets,
    StepTarget,
    step_idempotency_key,
)
from kora.ir.agent_secrets import UNENFORCED, NamespaceSecretPolicy, RuntimeEnforcement
from kora.ir.json import JsonObject
from kora.observability import LoggingSettings, SecretAdmissionError
from kora.protocols.metadata import ProtocolName, parse_protocol_name
from kora.protocols.secret_value import SecretScope, encode_step_request
from kora.protocols.step import StepContract, StepEffect, StepError, StepPin, StepResult

DEFAULT_LIMITS = StepLimits()
FIXTURES = Path(__file__).with_name("step_fixtures")
CHECK = FIXTURES / "check_score.py"
RECORD = FIXTURES / "record_score.py"
INPUT: JsonObject = {
    "type": "object",
    "properties": {"score": {"type": "integer", "minimum": 0, "maximum": 100}},
    "required": ["score"],
    "additionalProperties": False,
}
OUTPUT: JsonObject = {
    "type": "object",
    "properties": {"accepted": {"type": "boolean"}},
    "required": ["accepted"],
    "additionalProperties": False,
}
POLICY = NamespaceSecretPolicy(False, True)
RUNTIME = RuntimeEnforcement(True, False)
DATABASE = "secret://file/scores"
SECRETS = frozenset({DATABASE})
CAPABILITIES = frozenset({"scores_db"})


@pytest.fixture
def capture() -> Generator[Capture]:
    with captured(CONFORMANCE_COMPONENT, LoggingSettings(), "step", utc_now) as active:
        yield active


def installed(
    path: Path = CHECK,
    effect: StepEffect = StepEffect.READ_ONLY,
    *,
    secrets: frozenset[str] = frozenset(),
) -> InstalledStep:
    digest = "sha256:" + sha256(path.read_bytes()).hexdigest()
    pin = StepPin(path.stem, "1.0.0-rc.1+local", digest)
    contract = StepContract(pin, INPUT, OUTPUT, effect, CAPABILITIES, secrets)
    return InstalledStep(contract, path)


def binding(entry: InstalledStep) -> StepBinding:
    target = StepTarget("team", "version", "quality", entry.contract.pin)
    return StepBinding(target, POLICY, CAPABILITIES, SECRETS)


def registry(entry: InstalledStep) -> StepRegistry:
    return StepRegistry((entry,), (binding(entry),), CAPABILITIES, RUNTIME)


def script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fixture.py"
    path.write_text(body, encoding="utf-8")
    return path


async def run(
    entry: InstalledStep,
    *,
    inputs: object = None,
    limits: StepLimits = DEFAULT_LIMITS,
    secrets: StepSecrets | None = None,
    cancelled: asyncio.Event | None = None,
) -> StepResult:
    return await registry(entry).execute(
        binding(entry).target,
        run_id="run",
        node_instance_id="node1",
        inputs={"score": 90} if inputs is None else inputs,
        limits=limits,
        secrets=secrets,
        cancelled=cancelled,
    )


@pytest.mark.asyncio
async def test_read_only_check_returns_validated_output_and_evidence() -> None:
    entry = installed()
    worker = registry(entry)
    target = binding(entry).target

    available = worker.advertised()
    result = await run(entry)

    assert parse_protocol_name("step") is ProtocolName.STEP
    assert available == (target,)
    assert result.output == {"accepted": True}
    assert result.error is None
    (attempt,) = result.attempts
    assert attempt.pin == entry.contract.pin
    assert attempt.effect is StepEffect.READ_ONLY
    assert attempt.number == 1
    assert attempt.step_idempotency_key == step_idempotency_key(target, "run", "node1")
    assert attempt.step_idempotency_key != step_idempotency_key(target, "run", "node2")
    assert (
        step_idempotency_key(target, "other", "node1") != attempt.step_idempotency_key
    )


@pytest.mark.asyncio
async def test_business_refusal_retries_to_the_limit() -> None:
    entry = installed()
    limits = StepLimits(max_attempts=3)

    result = await run(entry, inputs={"score": 1}, limits=limits)

    assert result.error is StepError.STEP_FAILED
    assert result.output is None
    assert [a.number for a in result.attempts] == [1, 2, 3]
    assert all(a.error is StepError.STEP_FAILED for a in result.attempts)
    assert len({a.step_idempotency_key for a in result.attempts}) == 1


@pytest.mark.asyncio
async def test_sqlite_commit_then_lost_reply_retries_one_write(
    tmp_path: Path, capture: Capture
) -> None:
    database = tmp_path / "scores.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE scores(id TEXT PRIMARY KEY, score INTEGER)")
    source = RECORD.read_text(encoding="utf-8")
    marker = tmp_path / "first_call"
    path = script(
        tmp_path,
        source
        + f"""
from pathlib import Path
marker = Path({str(marker)!r})
if not marker.exists():
    marker.touch()
    sys.exit(1)
""",
    )
    entry = installed(path, StepEffect.IDEMPOTENT_WRITE, secrets=SECRETS)
    scope = capture.scope
    secrets = StepSecrets(scope, {DATABASE: scope.admit(str(database))})

    result = await run(entry, secrets=secrets)
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute("SELECT id, score FROM scores").fetchall()

    assert result.output == {"accepted": True}
    assert result.error is None
    first, second = result.attempts
    assert first.error is StepError.STEP_FAILED
    assert second.error is None
    assert first.step_idempotency_key == second.step_idempotency_key
    assert rows == [(first.step_idempotency_key, 90)]
    assert str(database) not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "effect", [StepEffect.NON_IDEMPOTENT_WRITE, StepEffect.READ_ONLY]
)
async def test_retry_depends_on_installed_effect(
    tmp_path: Path, effect: StepEffect
) -> None:
    marker = tmp_path / "calls"
    path = script(
        tmp_path,
        f"""
from pathlib import Path
with Path({str(marker)!r}).open("a") as stream:
    stream.write("x")
raise SystemExit(7)
""",
    )
    entry = installed(path, effect)

    result = await run(entry)

    unsafe = effect is StepEffect.NON_IDEMPOTENT_WRITE
    assert result.error is StepError.STEP_FAILED
    assert marker.read_text() == ("x" if unsafe else "xx")
    assert result.attempts[0].requires_review is unsafe


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inputs",
    [
        {"score": 101},
        {"score": True},
        {"score": 90, "extra": 1},
        {},
        {"score": float("nan")},
        {"score": "90"},
        [90],
    ],
)
async def test_invalid_input_never_starts(inputs: object) -> None:
    entry = installed()

    result = await run(entry, inputs=inputs)

    assert result == StepResult(StepError.INPUT_INVALID)


@pytest.mark.asyncio
async def test_stdin_limit_includes_envelope() -> None:
    entry = installed()

    result = await run(entry, limits=StepLimits(input_bytes=32))

    assert result == StepResult(StepError.INPUT_INVALID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b'{"accepted": 1}',
        b'{"accepted": true, "x": 1}',
        b'{"accepted": true, "accepted": false}',
        b"[]",
        b"{}{}",
        b"\xff",
        b'{"accepted": NaN}',
        b'{"accepted": true}' + b" " * 64,
    ],
)
async def test_invalid_stdout_is_terminal(tmp_path: Path, raw: bytes) -> None:
    path = script(tmp_path, f"import sys\nsys.stdout.buffer.write({raw!r})")
    entry = installed(path)

    result = await run(entry, limits=StepLimits(output_bytes=64))

    assert result.error is StepError.OUTPUT_INVALID
    assert result.output is None
    assert len(result.attempts) == 1


@pytest.mark.asyncio
async def test_overflow_terminates_a_continuous_writer(tmp_path: Path) -> None:
    path = script(tmp_path, "import os\nwhile True:\n    os.write(1, b'x' * 65536)")
    entry = installed(path)

    result = await run(entry, limits=StepLimits(output_bytes=16, timeout_seconds=5))

    assert result.error is StepError.OUTPUT_INVALID
    assert len(result.attempts) == 1


@pytest.mark.asyncio
async def test_timeout_reaps_non_idempotent_step_without_retry(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    path = script(
        tmp_path,
        f"""
import os, signal
from pathlib import Path
Path({str(marker)!r}).write_text(str(os.getpid()))
signal.pause()
""",
    )
    entry = installed(path, StepEffect.NON_IDEMPOTENT_WRITE)

    result = await run(entry, limits=StepLimits(timeout_seconds=1, max_attempts=3))

    assert result.error is StepError.TIMEOUT
    (attempt,) = result.attempts
    assert attempt.requires_review
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [True, False])
async def test_cancel_reaps_process_and_closes_descendant_pipe(
    tmp_path: Path, external: bool
) -> None:
    ready = tmp_path / "ready"
    os.mkfifo(ready)
    path = script(
        tmp_path,
        f"""
import os, signal
if os.fork() == 0:
    signal.alarm(20)
    with open({str(ready)!r}, "w") as stream:
        stream.write(str(os.getppid()) + " " + os.getcwd())
signal.pause()
""",
    )
    entry = installed(path)
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    descriptor = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
    loop.add_reader(descriptor, started.set)
    task = asyncio.create_task(run(entry, cancelled=event))

    try:
        await asyncio.wait_for(started.wait(), 10)
        pid, directory = os.read(descriptor, 4096).decode().split(" ", 1)
        if external:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            result = None
        else:
            event.set()
            result = await asyncio.wait_for(task, 5)
    finally:
        loop.remove_reader(descriptor)
        os.close(descriptor)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    if not external:
        assert result is not None
        assert result.error is StepError.CANCELLED
        assert len(result.attempts) == 1
    assert not Path(directory).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)


@pytest.mark.asyncio
async def test_pre_cancelled_step_has_no_attempt() -> None:
    entry = installed()
    event = asyncio.Event()
    event.set()

    result = await run(entry, cancelled=event)

    assert result == StepResult(StepError.CANCELLED)


@pytest.mark.asyncio
@pytest.mark.parametrize("echo", [True, False])
async def test_only_bound_secret_reaches_stdin_and_cannot_be_returned(
    tmp_path: Path, capture: Capture, echo: bool
) -> None:
    plain = 'fixture-private-"value"-☃'
    scope = capture.scope
    secrets = StepSecrets(
        scope,
        {
            DATABASE: scope.admit(plain),
            "secret://file/other": scope.admit("unrelated-value"),
        },
    )
    path = script(
        tmp_path,
        f"""
import json, os, sys
values = json.load(sys.stdin)["secrets"]
if list(values) != [{DATABASE!r}]:
    sys.exit(2)
value = values[{DATABASE!r}]
if value in str(sys.orig_argv) or value in str(os.environ) or "HOME" in os.environ:
    sys.exit(3)
sys.stderr.write(value)
json.dump({{"message": value if {echo} else "ok"}}, sys.stdout)
""",
    )
    schema: JsonObject = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
        "additionalProperties": False,
    }
    original = installed(path, secrets=SECRETS)
    entry = replace(original, contract=replace(original.contract, output_schema=schema))

    result = await run(entry, secrets=secrets)
    records = capture.finish()

    assert result.error is (StepError.OUTPUT_INVALID if echo else None)
    assert result.output == (None if echo else {"message": "ok"})
    assert plain not in repr((records, secrets, result))
    assert b"fixture-private" not in capture.reader.data
    assert scope.released


@pytest.mark.parametrize("released", [False, True])
def test_step_request_refuses_foreign_or_released_secrets(
    capture: Capture, released: bool
) -> None:
    owner = SecretScope(capture.diagnostics)
    values = {DATABASE: owner.admit("offline-fixture")}
    if released:
        owner.release()
    scope = owner if released else capture.scope

    try:
        with pytest.raises(SecretAdmissionError) as error:
            encode_step_request({}, "request", SECRETS, scope, values)
    finally:
        owner.release()

    assert str(error.value) == "step secret unavailable"


@pytest.mark.asyncio
async def test_modified_installation_is_refused_after_successful_preflight(
    tmp_path: Path,
) -> None:
    path = script(tmp_path, CHECK.read_text())
    entry = installed(path)
    worker = registry(entry)
    target = binding(entry).target

    before = worker.preflight(target)
    path.write_text("raise SystemExit(1)")
    result = await worker.execute(
        target, run_id="run", node_instance_id="node1", inputs={"score": 90}
    )

    assert before is None
    assert worker.advertised() == ()
    assert result == StepResult(StepError.STEP_UNAVAILABLE)


@pytest.mark.parametrize(
    "reason",
    [
        "missing",
        "disabled",
        "version",
        "digest",
        "namespace",
        "graph",
        "node",
        "worker_capability",
        "binding_capability",
        "secret_policy",
        "missing_secret",
        "foreign_scope",
        "released",
        "network",
    ],
)
def test_preflight_refuses_incompatible_worker(reason: str, capture: Capture) -> None:
    entry = installed(RECORD, StepEffect.IDEMPOTENT_WRITE, secrets=SECRETS)
    grant = binding(entry)
    target = grant.target
    scope = capture.scope
    other = SecretScope(capture.diagnostics)
    values = {DATABASE: scope.admit("offline-fixture")}
    if reason == "version":
        target = replace(target, pin=replace(target.pin, version="2.0.0"))
    elif reason == "digest":
        target = replace(target, pin=replace(target.pin, digest="sha256:" + "a" * 64))
    elif reason == "namespace":
        target = replace(target, namespace_id="other")
    elif reason == "graph":
        target = replace(target, graph_version_id="v2")
    elif reason == "node":
        target = replace(target, node_id="other")
    elif reason == "binding_capability":
        grant = replace(grant, capabilities=frozenset())
    elif reason == "secret_policy":
        grant = replace(grant, allowed_secrets=frozenset())
    elif reason == "released":
        scope.release()
    worker = StepRegistry(
        () if reason == "missing" else (entry,),
        () if reason == "disabled" else (grant,),
        frozenset() if reason == "worker_capability" else CAPABILITIES,
        UNENFORCED if reason == "network" else RUNTIME,
    )
    secrets = StepSecrets(
        other if reason == "foreign_scope" else scope,
        {} if reason == "missing_secret" else values,
    )

    failure = worker.preflight(target, secrets)
    other.release()

    assert failure is StepError.STEP_UNAVAILABLE


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object"},
        {"type": "object", "additionalProperties": True},
        {"type": "string"},
        {**INPUT, "properties": {"score": {"type": "object"}}},
        {**INPUT, "properties": {"score": {"type": "array"}}},
        {**INPUT, "properties": {"score": {"type": "array", "items": True}}},
        {**INPUT, "properties": {"score": {"$ref": "https://invalid.example/schema"}}},
        {**INPUT, "required": "score"},
    ],
)
def test_contract_rejects_open_or_invalid_schema(schema: JsonObject) -> None:
    contract = installed().contract

    with pytest.raises(ValueError, match="step"):
        replace(contract, input_schema=schema)

    assert contract.input_schema == INPUT


@pytest.mark.parametrize("version", ["1", "1.0", "01.0.0", "1.0.0-01", "v1.0.0"])
def test_pin_requires_semver(version: str) -> None:
    pin = installed().contract.pin

    with pytest.raises(ValueError, match="step version"):
        replace(pin, version=version)

    assert pin.version == "1.0.0-rc.1+local"


@pytest.mark.asyncio
async def test_sqlite_reference_replay_preserves_the_original_score(
    tmp_path: Path, capture: Capture
) -> None:
    database = tmp_path / "scores.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE scores(id TEXT PRIMARY KEY, score INTEGER)")
    entry = installed(RECORD, StepEffect.IDEMPOTENT_WRITE, secrets=SECRETS)
    scope = capture.scope
    secrets = StepSecrets(scope, {DATABASE: scope.admit(str(database))})

    first = await run(entry, secrets=secrets)
    replay = await run(entry, secrets=secrets)
    conflict = await run(entry, inputs={"score": 60}, secrets=secrets)
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute("SELECT id, score FROM scores").fetchall()

    assert first.output == {"accepted": True}
    assert replay == first
    assert conflict.error is StepError.STEP_FAILED
    assert rows == [(first.attempts[0].step_idempotency_key, 90)]


@pytest.mark.parametrize("digest", ["", "sha256:0000", "sha256:" + "F" * 64])
def test_pin_requires_canonical_sha256(digest: str) -> None:
    pin = installed().contract.pin

    with pytest.raises(ValueError, match="pattern"):
        replace(pin, digest=digest)

    assert pin.digest == "sha256:" + sha256(CHECK.read_bytes()).hexdigest()


@pytest.mark.parametrize("ref", ["plain", "secret://file/../key", "secret://file//key"])
def test_secret_grants_require_exact_references(ref: str) -> None:
    contract = installed().contract

    with pytest.raises(ValueError, match="pattern|secret reference"):
        replace(contract, allowed_secrets=frozenset({ref}))

    assert contract.allowed_secrets == frozenset()


def test_registration_refuses_ambiguous_effects_for_one_pin() -> None:
    entry = installed()
    other = replace(
        entry, contract=replace(entry.contract, effect=StepEffect.NON_IDEMPOTENT_WRITE)
    )

    with pytest.raises(ValueError, match="ambiguous"):
        StepRegistry((entry, other), (binding(entry),), CAPABILITIES, RUNTIME)

    assert entry.contract.pin == other.contract.pin
