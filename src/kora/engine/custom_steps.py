import asyncio
import os
import signal
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import cast

from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator

from kora.ir.agent_secrets import NamespaceSecretPolicy, RuntimeEnforcement
from kora.ir.config import COMMAND_RESOURCE_MAX_BYTES
from kora.ir.json import MAX_CANONICAL_BYTES, JsonObject, JsonValue
from kora.ir.structured_json import (
    StructuredOutputValidationError,
    decode_json,
    encode_snapshot,
    snapshot,
)
from kora.observability import SecretAdmissionError
from kora.protocols.common import is_identifier
from kora.protocols.secret_patterns import SecretMatcher
from kora.protocols.secret_value import SecretRevealRefused, SecretScope, SecretValue
from kora.protocols.step import (
    StepAttempt,
    StepContract,
    StepEffect,
    StepError,
    StepPin,
    StepResult,
)


@dataclass(frozen=True, slots=True)
class InstalledStep:
    contract: StepContract
    module: Path

    def verified_source(self) -> bytes | None:
        if not self.module.is_absolute():
            return None
        try:
            fd = os.open(self.module, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return None
                source = stream.read(COMMAND_RESOURCE_MAX_BYTES + 1)
        except OSError:
            return None
        if not source or len(source) > COMMAND_RESOURCE_MAX_BYTES:
            return None
        if "sha256:" + sha256(source).hexdigest() != self.contract.pin.digest:
            return None
        return source


@dataclass(frozen=True, slots=True)
class StepTarget:
    namespace_id: str
    graph_version_id: str
    node_id: str
    pin: StepPin

    def __post_init__(self) -> None:
        if type(self.pin) is not StepPin or not all(
            is_identifier(value)
            for value in (self.namespace_id, self.graph_version_id, self.node_id)
        ):
            raise ValueError("invalid step target")


@dataclass(frozen=True, slots=True)
class StepBinding:
    target: StepTarget
    policy: NamespaceSecretPolicy
    capabilities: frozenset[str] = frozenset()
    allowed_secrets: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class StepSecrets:
    scope: SecretScope
    values: Mapping[str, SecretValue] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))


@dataclass(frozen=True, slots=True)
class StepLimits:
    timeout_seconds: float = 30
    input_bytes: int = MAX_CANONICAL_BYTES
    output_bytes: int = MAX_CANONICAL_BYTES
    max_attempts: int = 2

    def __post_init__(self) -> None:
        if type(self.timeout_seconds) not in (int, float) or not (
            0 < self.timeout_seconds <= 3600
        ):
            raise ValueError("invalid step timeout")
        for size in (self.input_bytes, self.output_bytes):
            if type(size) is not int or not 1 <= size <= MAX_CANONICAL_BYTES:
                raise ValueError("invalid step byte limit")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 100:
            raise ValueError("invalid step retry limit")


def step_idempotency_key(target: StepTarget, run_id: str, node_instance_id: str) -> str:
    if not is_identifier(run_id) or not is_identifier(node_instance_id):
        raise ValueError("invalid step execution identity")
    pin = target.pin
    identity = encode_snapshot(
        [
            "kora.step.v1",
            target.namespace_id,
            target.graph_version_id,
            target.node_id,
            run_id,
            node_instance_id,
            pin.name,
            pin.version,
            pin.digest,
        ]
    )
    return sha256(identity).hexdigest()


class StepRegistry:
    def __init__(
        self,
        installed: tuple[InstalledStep, ...],
        allowlist: tuple[StepBinding, ...],
        capabilities: frozenset[str],
        runtime: RuntimeEnforcement,
    ) -> None:
        self._installed = {
            entry.contract.pin: replace(entry, contract=replace(entry.contract))
            for entry in installed
        }
        self._bindings = {
            entry.target: replace(
                entry,
                capabilities=frozenset(entry.capabilities),
                allowed_secrets=frozenset(entry.allowed_secrets),
            )
            for entry in allowlist
        }
        if len(installed) != len(self._installed) or len(allowlist) != len(
            self._bindings
        ):
            raise ValueError("ambiguous step registration")
        self._capabilities = frozenset(capabilities)
        self._runtime = runtime

    def _select(
        self, target: StepTarget, secrets: StepSecrets | None
    ) -> tuple[StepContract, bytes] | None:
        entry = self._installed.get(target.pin)
        binding = self._bindings.get(target)
        if entry is None or binding is None:
            return None
        contract = entry.contract
        if not contract.capabilities <= self._capabilities & binding.capabilities:
            return None
        required = contract.allowed_secrets
        if required:
            if (
                secrets is None
                or secrets.scope.released
                or not required <= binding.allowed_secrets
                or (
                    binding.policy.require_network_enforcement
                    and not self._runtime.enforces_network_policy
                )
            ):
                return None
            for ref in required:
                value = secrets.values.get(ref)
                if type(value) is not SecretValue or not value.belongs_to(
                    secrets.scope
                ):
                    return None
        source = entry.verified_source()
        return None if source is None else (contract, source)

    def preflight(
        self, target: StepTarget, secrets: StepSecrets | None = None
    ) -> StepError | None:
        if self._select(target, secrets) is None:
            return StepError.STEP_UNAVAILABLE
        return None

    def advertised(self, secrets: StepSecrets | None = None) -> tuple[StepTarget, ...]:
        return tuple(
            target
            for target in self._bindings
            if self.preflight(target, secrets) is None
        )

    async def execute(
        self,
        target: StepTarget,
        *,
        run_id: str,
        node_instance_id: str,
        inputs: object,
        limits: StepLimits = StepLimits(),
        secrets: StepSecrets | None = None,
        cancelled: asyncio.Event | None = None,
    ) -> StepResult:
        key = step_idempotency_key(target, run_id, node_instance_id)
        attempts: list[StepAttempt] = []
        output: JsonObject | None = None
        try:
            data = snapshot(inputs, max_bytes=limits.input_bytes)
        except StructuredOutputValidationError:
            return StepResult(StepError.INPUT_INVALID)
        for number in range(1, limits.max_attempts + 1):
            if cancelled is not None and cancelled.is_set():
                return StepResult(StepError.CANCELLED, tuple(attempts))
            selection = self._select(target, secrets)
            if selection is None:
                return StepResult(StepError.STEP_UNAVAILABLE, tuple(attempts))
            contract, source = selection
            try:
                matcher = SecretMatcher(
                    secrets.scope.result_spellings() if secrets else ()
                )
                if not _valid(data, contract.input_schema, matcher):
                    return StepResult(StepError.INPUT_INVALID, tuple(attempts))
                payload = _request(contract, secrets, data, key)
            except (SecretAdmissionError, SecretRevealRefused):
                return StepResult(StepError.STEP_UNAVAILABLE, tuple(attempts))
            if len(payload) > limits.input_bytes:
                return StepResult(StepError.INPUT_INVALID, tuple(attempts))
            try:
                reply = await _dispatch(source, payload, limits, cancelled)
            except OSError:
                reply = StepError.STEP_UNAVAILABLE
            output = None
            if isinstance(reply, bytes):
                output = _output(reply, contract.output_schema, matcher, limits)
                error = StepError.OUTPUT_INVALID if output is None else None
            else:
                error = reply
            attempts.append(
                StepAttempt(target.pin, contract.effect, key, number, error)
            )
            if error not in (
                StepError.STEP_FAILED,
                StepError.TIMEOUT,
            ) or contract.effect not in (
                StepEffect.READ_ONLY,
                StepEffect.IDEMPOTENT_WRITE,
            ):
                break
        return StepResult(attempts[-1].error, tuple(attempts), output)


def _request(
    contract: StepContract, secrets: StepSecrets | None, data: JsonValue, key: str
) -> bytes:
    supplied: JsonObject = {}
    if secrets is not None:
        for ref in contract.allowed_secrets:
            supplied[ref] = secrets.values[ref].reveal()
    return encode_snapshot(
        {"input": data, "step_idempotency_key": key, "secrets": supplied}
    )


def _valid(data: JsonValue, schema: JsonObject, matcher: SecretMatcher) -> bool:
    return (
        isinstance(data, dict)
        and not matcher.hits(encode_snapshot(data))
        and cast("Validator", Draft202012Validator(schema)).is_valid(data)
    )


def _output(
    raw: bytes, schema: JsonObject, matcher: SecretMatcher, limits: StepLimits
) -> JsonObject | None:
    try:
        data = snapshot(decode_json(raw), max_bytes=limits.output_bytes)
    except StructuredOutputValidationError:
        return None
    if isinstance(data, dict) and _valid(data, schema, matcher):
        return data
    return None


async def _dispatch(
    source: bytes, payload: bytes, limits: StepLimits, cancelled: asyncio.Event | None
) -> bytes | StepError:
    with TemporaryDirectory(prefix="kora-step-") as directory:
        module = Path(directory) / "step.py"
        module.write_bytes(source)
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(module),
                cwd=directory,
                env={},
                start_new_session=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=limits.output_bytes + 1,
            )
        )
        try:
            process = await asyncio.shield(launch)
        except asyncio.CancelledError:
            await _shutdown(await launch)
            raise
        try:
            if cancelled is not None and cancelled.is_set():
                return StepError.CANCELLED
            return await _monitor(process, payload, limits, cancelled)
        finally:
            cleanup = asyncio.create_task(_shutdown(process))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise


async def _monitor(
    process: asyncio.subprocess.Process,
    payload: bytes,
    limits: StepLimits,
    cancelled: asyncio.Event | None,
) -> bytes | StepError:
    exchange = asyncio.create_task(_exchange(process, payload, limits.output_bytes))
    tasks: list[asyncio.Task[object]] = [exchange]
    if cancelled is not None:
        tasks.append(asyncio.create_task(cancelled.wait()))
    try:
        done, _ = await asyncio.wait(
            tasks,
            timeout=limits.timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancelled is not None and cancelled.is_set():
            return StepError.CANCELLED
        if exchange not in done:
            return StepError.TIMEOUT
        return exchange.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _shutdown(process: asyncio.subprocess.Process) -> None:
    async with asyncio.timeout(5):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            await _reap(process)
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            raise
        await _reap(process)


async def _reap(process: asyncio.subprocess.Process) -> None:
    if process.stdout is not None:
        while await process.stdout.read(65536):
            continue
    await process.wait()


async def _exchange(
    process: asyncio.subprocess.Process, payload: bytes, limit: int
) -> bytes | StepError:
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("step pipes unavailable")
    process.stdin.write(payload)
    process.stdin.close()
    try:
        await process.stdout.readexactly(limit + 1)
    except asyncio.IncompleteReadError as end:
        if await process.wait() != 0:
            return StepError.STEP_FAILED
        return end.partial
    return StepError.OUTPUT_INVALID
