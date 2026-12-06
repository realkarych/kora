import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Final

import pytest
from pydantic import TypeAdapter

from kora.conformance.capture import Capture
from kora.conformance.common import context_for, kora_capture
from kora.executor.digests import object_digest
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.fake import FakeHarness
from kora.plugins.harness.fake.script import ScriptSource
from kora.plugins.runtime.local.agent import (
    SCRIPT_LIMIT,
    AgentSession,
    AgentSources,
    ProductionResolver,
    RefusingPolicies,
    agent_admission,
)
from kora.plugins.runtime.local.command import COMPONENT
from kora.plugins.runtime.local.completed import recorded_exited, sealed_finalization
from kora.plugins.runtime.local.control import observe_finalization
from kora.plugins.runtime.local.installation import InstallationConfiguration
from kora.plugins.runtime.local.launch import ExpectedBinary
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.runtime import LocalRuntime
from kora.plugins.runtime.local.workload_session import Completion
from kora.plugins.runtime.local.workspace import Admitted
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import ExecutionDeadline
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import (
    AgentExecution,
    EventSink,
    LaunchContext,
    LaunchInputs,
    SessionResult,
    SessionSpec,
)
from kora.protocols.identity import Handle, ProcessIdentity
from kora.protocols.policy import PolicyClient
from kora.protocols.runtime import (
    SessionFailedObservation,
    SessionObservation,
    SessionResultObservation,
    Workload,
)
from kora.protocols.secret_value import SecretRevealRefused, SecretScope
from kora.protocols.time import Clock, SystemClock
from kora.protocols.vcs import WorkspaceRef
from kora.runner.agent import (
    CANCEL_SETTLE_NS,
    INTERRUPT_GRACE_NS,
    KILL_SETTLE_NS,
    STOP_DEADLINE_NS,
    ResultPreparation,
)
from kora.runner.calls import CallScope
from kora.runner.channels import ChannelError, ChannelFailure
from kora.runner.filesystem import FilesystemError, open_local_directory
from kora.runner.identity import NativeIdentityReader
from kora.runner.journal import SYNC_DEADLINE_NS
from kora.runner.peers import kernel_source
from kora.runner.registry import (
    AttemptKey,
    Completed,
    ControlFileRef,
    Running,
    TransitionExecutor,
)
from kora.runner.session_result import (
    FINALIZATION_NAME,
    RESULT_DIRECTORY,
    RESULT_NAME,
    PreparedObservation,
    ResultFile,
    digest_of,
    prepare_observation,
    read_observation,
)
from kora.runner.sink import BATCH_WINDOW_NS, QUEUE_RECORDS
from kora.testing.local import TESTING_PRICE_TABLE, script_chunks, script_item
from kora.testing.local import testing_runner_command as runner_command
from kora.testing.runner import AllowDenyPolicies
from kora.testing.runner import testing_sources as compose_sources
from kora.testing.script import FakeScript
from tests.plugins.harness.fake.fake_support import result, tool_call, turn, usage
from tests.plugins.runtime.local.test_command import attempt_directory, journal_events
from tests.plugins.runtime.local.test_command_capture import observational_refusal
from tests.plugins.runtime.local.test_command_observation import (
    SUBMITTER,
    unless_busy,
)
from tests.plugins.runtime.local.test_command_workspace import (
    FAKE_COMMIT,
    OTHER_COMMIT,
    kinds,
    request,
    step_plan,
)
from tests.plugins.runtime.local.test_completion import completed_entry
from tests.plugins.runtime.local.test_release import with_runner
from tests.plugins.runtime.local.testing_support import (
    attempt,
    completed_script,
    composition,
)
from tests.protocols.runtime_documents import publish_plan, resource_ref, workload
from tests.runner.agent_support import (
    FAKE_SPEC,
    PAUSE,
    FakeResolver,
    GatedClock,
    GatedScript,
    HeldWriter,
    JournalProxy,
    ObservedFakeHarness,
    SteppedClock,
    execution,
    journal_threads_exited,
    make_world,
    script,
)
from tests.support.local_delivery import ReapedSession
from tests.support.local_peers import CONDITION_SECONDS, until
from tests.support.local_runners import (
    open_spawning,
    reap_runners,
    short_directory,
    submitted,
)
from tests.support.local_runtime import (
    private_directory,
    protocol_error,
    runtime_context,
    state_root,
)

__all__ = ["kora_capture"]

AGENT_CONFIG: Final[JsonObject] = {
    "harness": "claude",
    "prompt": "fix the build",
    "workspace": {"repo": "local"},
}
COMMAND_CONFIG: Final[JsonObject] = {
    "cmd": [sys.executable, "-I", "-c", "pass"],
    "workspace": {"repo": "local"},
}
DEADLINE: Final[ExecutionDeadline] = ExecutionDeadline(
    at=datetime(2030, 1, 1, tzinfo=UTC),
    scope_kind="attempt",
    scope_id="attempt-1",
    clock_uncertainty=timedelta(0),
    grace=timedelta(seconds=30),
)
ARTIFACT_INPUTS: Final[JsonObject] = {
    "plan": {
        "artifact_version_id": "version-1",
        "payload_digest": "sha256:" + "0" * 64,
        "type_name": "Plan",
    }
}


@dataclass(frozen=True)
class Refusal:
    agent: dict[str, object]
    command: dict[str, object] | None
    code: str


def agent_only(changes: dict[str, object]) -> Refusal:
    return Refusal(changes, None, "workload_kind_unavailable")


def config(field: str, value: object) -> Refusal:
    return Refusal(
        {"resolved_config": {**AGENT_CONFIG, field: value}},
        {"resolved_config": {**COMMAND_CONFIG, field: value}},
        "workload_kind_unavailable",
    )


def same(
    changes: dict[str, object], code: str = "workload_kind_unavailable"
) -> Refusal:
    return Refusal(changes, changes, code)


PROTECTED: Final[JsonObject] = request(
    "/repository", FAKE_COMMIT, protected=("secrets/**",)
)
REFUSALS: Final[dict[str, Refusal]] = {
    "missing_stall": agent_only({"limits": {}}),
    "noncanonical_stall": agent_only({"limits": {"stall_after_us": "01"}}),
    "negative_stall": agent_only({"limits": {"stall_after_us": "-1"}}),
    "fractional_stall": agent_only({"limits": {"stall_after_us": "1.5"}}),
    "env": same({"env": {"LANG": "C.UTF-8"}}),
    "secret_refs": same({"secret_refs": {"API_TOKEN": "secret://env/API_TOKEN"}}),
    "harness_credentials": same(
        {"harness_credentials": {"ANTHROPIC_API_KEY": "secret://env/ANTHROPIC"}}
    ),
    "resources": same({"resources": [resource_ref()]}),
    "artifact_inputs": same({"artifact_inputs": ARTIFACT_INPUTS}),
    "publish": same({"publish": publish_plan()}),
    "protected_paths": same(
        {"checkout": step_plan("pass"), "checkout_request": PROTECTED},
        "protected_paths_unsupported",
    ),
    "limits": Refusal(
        {"limits": {"max_events": 10, "stall_after_us": "900000000", "max_turns": 3}},
        {"limits": {"max_turns": 3}},
        "workload_kind_unavailable",
    ),
    "plan_executor": same({"plan_executor": "worker_host"}),
    "config_field": config("unknown", True),
    "config_extension": config("x-extension", True),
    "config_env": config("env", {"LANG": "C.UTF-8"}),
    "config_secret_env": config("secret_env", {"TOKEN": "TOKEN"}),
    "config_network_policy": config("network_policy", {"egress": []}),
    "config_runtime": config("runtime", "local"),
    "config_vcs": config("vcs", "git"),
    "config_sandbox": config("sandbox", "read_only"),
    "config_permission_mode": config("permission_mode", "plan"),
    "config_trust_repo_config": config("trust_repo_config", False),
    "config_output_schema": config("output_schema", {"type": "object"}),
    "config_hooks": config("hooks", {}),
    "config_mcp_servers": config("mcp_servers", {}),
    "config_skills": config("skills", ["review"]),
    "config_subagents": config("subagents", []),
    "config_tool_policy": config("tool_policy", {"allow": [], "deny": []}),
    "workspace_ref_checkout": same(
        {
            "checkout": {
                "attempt_id": "attempt-1",
                "root": "/workspace",
                "repo": "/repository",
                "commit": FAKE_COMMIT,
                "base_commit": FAKE_COMMIT,
                "branch": None,
            },
            "checkout_request": request("/repository", FAKE_COMMIT),
        }
    ),
    "no_checkout_request": agent_only({"checkout_request": None}),
    "null_session_spec": agent_only({"session_spec": None}),
    "execution_request": agent_only({"execution_request": {"node": "fix"}}),
}


def agent_fields(harness: str = "claude") -> dict[str, object]:
    document = execution(harness=harness)
    return {
        "kind": "agent",
        "plan_executor": "runner",
        "publish": None,
        "env": {},
        "secret_refs": {},
        "harness_credentials": {},
        "artifact_inputs": {},
        "resources": [],
        "limits": {"stall_after_us": "900000000"},
        "deadline": None,
        "resolved_config": AGENT_CONFIG,
        "execution_request": document,
        "execution_request_digest": object_digest(document),
        "session_spec": FAKE_SPEC,
        "checkout": step_plan(f"print({FAKE_COMMIT!r})"),
        "checkout_request": request(
            "/repository", FAKE_COMMIT, (FAKE_COMMIT, OTHER_COMMIT)
        ),
    }


def agent_workload(runtime: LocalRuntime, harness: str = "claude") -> Workload:
    return submitted(runtime, "attempt-1", **agent_fields(harness))


def detached_workload(changes: dict[str, object]) -> Workload:
    base = Workload.model_validate_json(json.dumps(workload(**agent_fields())))
    return changed(base, changes)


def changed(base: Workload, changes: dict[str, object]) -> Workload:
    document = {**base.model_dump(mode="json"), **changes}
    return Workload.model_validate_json(json.dumps(document))


def command_document(changes: dict[str, object]) -> Workload:
    fields: dict[str, object] = {
        **agent_fields(),
        "kind": "command",
        "limits": {},
        "session_spec": None,
        "resolved_config": COMMAND_CONFIG,
        "checkout": workload()["checkout"],
        "checkout_request": None,
    }
    base = Workload.model_validate_json(json.dumps(workload(**fields)))
    return changed(base, changes)


@asynccontextmanager
async def agent_runtime(
    tmp_path: Path, capture: Capture, runner: Sequence[str] | None
) -> AsyncGenerator[tuple[LocalRuntime, ProtocolContext, Path]]:
    root = state_root(tmp_path)
    ctx = runtime_context(capture)
    with short_directory() as base:
        runtime = await open_spawning(root, ctx, base / "sockets", runner=runner)
        try:
            yield runtime, ctx, root
        finally:
            await runtime.close()
            reap_runners(root)


@asynccontextmanager
async def agent_session(
    tmp_path: Path,
    capture: Capture,
    sources: AgentSources,
    clock: Clock,
    *,
    bind_socket: bool = True,
    prepare_result: ResultPreparation = prepare_observation,
    registration: tuple[AttemptKey, ProcessIdentity] | None = None,
    stop_error: tuple[type[Exception], str] | None = None,
) -> AsyncGenerator[tuple[AgentSession, Path]]:
    attempt = private_directory(tmp_path.resolve(), "attempt")
    directory = open_local_directory(attempt)
    reaper = AdoptedReaper()
    session = AgentSession(
        directory,
        str(attempt / "candidate"),
        capture.diagnostics,
        clock,
        reaper,
        sources,
        NativeIdentityReader(clock=clock),
        prepare_result=prepare_result,
        registration=registration,
    )
    if bind_socket:
        session.bind_launch_socket(attempt / "unused-socket")
    try:
        yield session, attempt
    finally:
        session.fence()
        session.close_journal()
        try:
            if stop_error is None:
                await session.stop()
            else:
                error, message = stop_error
                with pytest.raises(error, match=message):
                    await session.stop()
        finally:
            try:
                await reaper.stop()
            finally:
                directory.close()


async def started(runtime: LocalRuntime, ctx: ProtocolContext) -> Handle:
    handle = await runtime.submit(agent_workload(runtime), ctx)
    source = FakeScript.model_validate(
        {
            "end": "completed",
            "on_interrupt": "acknowledge",
            "steps": [turn("m1", "hello"), {"kind": "result", "status": "success"}],
        }
    )
    buffer = source.serialise()
    await runtime.transfer_in(handle, script_item(buffer), script_chunks(buffer), ctx)
    await unless_busy(lambda: runtime.start(handle, ctx))
    return handle


async def sealed(
    runtime: LocalRuntime, handle: Handle, ctx: ProtocolContext
) -> SessionObservation:
    return await unless_busy(lambda: runtime.session_observation(handle, ctx))


def result_file(root: Path, runtime: LocalRuntime) -> Path:
    attempt = attempt_directory(root, runtime, "attempt-1")
    return attempt / "control" / RESULT_DIRECTORY / RESULT_NAME


def tampered(path: Path) -> None:
    altered = bytearray(path.read_bytes())
    altered[len(altered) // 2] ^= 1
    path.chmod(0o600)
    path.write_bytes(bytes(altered))
    path.chmod(0o400)


def journal(root: Path, runtime: LocalRuntime) -> list[str]:
    return kinds(attempt_directory(root, runtime, "attempt-1") / "journal.jsonl")


def writer_threads_exited() -> bool:
    for thread in threading.enumerate():
        if thread.name == "kora-journal":
            thread.join(CONDITION_SECONDS)
    return all(thread.name != "kora-journal" for thread in threading.enumerate())


def agent_events(capture: Capture) -> list[dict[str, object]]:
    return [
        {key: record[key] for key in sorted(record) if key in {"outcome", "level"}}
        for record in capture.finish()
        if record.get("event") == "runtime.local.agent"
    ]


def refusal_of(call: Callable[[], object]) -> tuple[str, bool]:
    try:
        call()
    except KoraProtocolError as error:
        return error.code, error.retryable
    pytest.fail("the call did not refuse", pytrace=False)


def code_of_call(call: Callable[[], object]) -> str:
    try:
        call()
    except KoraProtocolError as error:
        return error.code
    pytest.fail("the call did not refuse", pytrace=False)


async def refused_start(session: AgentSession | ReapedSession, work: Workload) -> str:
    session.accept(SUBMITTER, None, work)
    try:
        await asyncio.to_thread(session.supervise, SUBMITTER, False, work, lambda: None)
    except KoraProtocolError as error:
        return error.code
    pytest.fail("the workload was admitted", pytrace=False)


@pytest.mark.asyncio
async def test_local_runner_hosts_agent_workload(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with agent_runtime(tmp_path, kora_capture, runner_command()) as (
        runtime,
        ctx,
        root,
    ):
        handle = await started(runtime, ctx)

        observation = await sealed(runtime, handle, ctx)
        status = await runtime.status(handle, ctx)
        command_only = await protocol_error(runtime.command_observation(handle, ctx))
        without_basis = await protocol_error(runtime.session_finalization(handle, ctx))
        sidecar = result_file(root, runtime).with_name(FINALIZATION_NAME)
        recorded = journal(root, runtime)

    assert isinstance(observation, SessionResultObservation)
    assert observation.result.stop_reason == "completed"
    assert observation.cause is None
    assert observation.journal_complete
    assert (status.state, status.phase, status.exit_code) == ("exited", "complete", 0)
    assert command_only.code == "workload_kind_unavailable"
    assert without_basis.code == "session_unobserved"
    assert not sidecar.exists()
    assert recorded.count("transfer.materialised") == 1
    assert [kind for kind in recorded if kind != "transfer.materialised"] == [
        "runner.workspace_prepared",
        "runner.session_spec",
        "turn",
        "result",
        "runner.session_result",
    ]


@pytest.mark.asyncio
async def test_agent_attempt_completes_and_releases(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with agent_runtime(tmp_path, kora_capture, runner_command()) as (
        runtime,
        ctx,
        root,
    ):
        handle = await started(runtime, ctx)
        live = await sealed(runtime, handle, ctx)
        running = await protocol_error(runtime.release(handle, ctx))

        record = await unless_busy(lambda: runtime.quiescence(handle, ctx))
        entry = completed_entry(runtime)
        await until(lambda: recorded_exited(NativeIdentityReader(), entry.runner))
        after_exit = await runtime.session_observation(handle, ctx)
        status = await runtime.status(handle, ctx)
        later_start = await protocol_error(runtime.start(handle, ctx))
        path = result_file(root, runtime)
        original = path.read_bytes()
        tampered(path)
        corrupted = await protocol_error(runtime.session_observation(handle, ctx))
        recorded = journal(root, runtime)
        attempt = attempt_directory(root, runtime, "attempt-1")
        before = frozenset(os.listdir(attempt))
        holder = subprocess.Popen(
            (sys.executable, "-I", "-c", "import time; time.sleep(60)")
        )
        try:
            with_runner(runtime, holder.pid)
            alive = await protocol_error(runtime.release(handle, ctx))
            kept = path.exists()
        finally:
            holder.kill()
            holder.wait()

        await runtime.release(handle, ctx)
        released = runtime.registry.entry(runtime.registry.key("attempt-1"))
        await runtime.release(handle, ctx)
        repeated = runtime.registry.entry(runtime.registry.key("attempt-1"))
        after_release = await protocol_error(runtime.session_observation(handle, ctx))
        released_status = await runtime.status(handle, ctx)
        name = runtime.registry.key("attempt-1").name
        registry = frozenset(os.listdir(root / "registry"))

    digest = "sha256:" + hashlib.sha256(original).hexdigest()
    assert entry.quiescence == record
    assert entry.exit_code == 0
    assert entry.result is not None
    assert entry.result.kind == "agent"
    assert entry.result.ref == ControlFileRef(
        name=RESULT_NAME, size=len(original), digest=digest
    )
    assert after_exit == live
    assert (status.state, status.phase, status.exit_code) == ("exited", "complete", 0)
    assert later_start.code == "attempt_completed"
    assert corrupted.code == "integrity_error"
    assert recorded[-2:] == ["runner.session_result", "runner.quiescence"]
    assert (running.code, running.retryable) == ("attempt_running", True)
    assert (alive.code, alive.retryable) == ("runner_unreachable", True)
    assert kept
    assert before >= {"journal.jsonl", "candidate", "control"}
    assert not attempt.exists()
    assert isinstance(released, Completed)
    assert released.released_at is not None
    assert released.result == entry.result
    assert repeated == released
    assert after_release.code == "attempt_retired"
    assert (released_status.state, released_status.exit_code) == ("exited", 0)
    assert {f"{name}.json", f"{name}.lock"} <= registry


@pytest.mark.asyncio
async def test_session_result_is_runner_owned(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with agent_runtime(tmp_path, kora_capture, runner_command()) as (
        runtime,
        ctx,
        root,
    ):
        handle = await started(runtime, ctx)
        observation = await sealed(runtime, handle, ctx)
        attempt = attempt_directory(root, runtime, "attempt-1")
        path = result_file(root, runtime)
        planted = attempt / "candidate" / RESULT_NAME
        planted.write_bytes(path.read_bytes())
        mode = path.stat().st_mode & 0o777
        events = [
            json.loads(line)
            for line in (attempt / "journal.jsonl").read_text().splitlines()
        ]
        recorded = events[-1]["data"]
        digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        unplanted = await runtime.session_observation(handle, ctx)
        tampered(path)
        corrupted = await protocol_error(runtime.session_observation(handle, ctx))

    assert attempt / "candidate" not in path.parents
    assert mode == 0o400
    assert events[-1]["kind"] == "runner.session_result"
    assert recorded == {"digest": digest, "size": len(path.read_bytes())}
    assert unplanted == observation
    assert corrupted.code == "integrity_error"


@pytest.mark.asyncio
async def test_agent_session_maps_finalization_snapshot(
    tmp_path: Path, kora_capture: Capture
) -> None:
    source = FakeScript.model_validate(
        {
            "end": "completed",
            "on_interrupt": "acknowledge",
            "steps": [
                turn("turn-1", "local finalization"),
                tool_call("Read", "denied-read", arguments={"file_path": "seed.txt"}),
                usage("turn-1", 1),
                result(),
            ],
        }
    )
    async with composition(tmp_path, kora_capture) as local:
        runtime, ctx = local.runtime, local.ctx
        work = await local.workload("attempt-1", source)
        spec = work.session_spec
        assert spec is not None
        request_value: JsonObject = {
            **work.execution_request,
            "policy_layers": {
                "namespace": {"allow": [], "deny": []},
                "node": {"allow": [], "deny": ["Read"]},
            },
        }
        work = work.model_copy(
            update={
                "execution_request": AgentExecution.model_validate(
                    request_value
                ).model_dump(mode="json"),
                "execution_request_digest": object_digest(request_value),
            }
        )
        handle = await runtime.submit(work, ctx)
        buffer = source.serialise()
        await runtime.transfer_in(
            handle, script_item(buffer), script_chunks(buffer), ctx
        )
        key = runtime.registry.key(handle.attempt_id)
        path = attempt(local) / "control" / RESULT_DIRECTORY

        before = ctx.clock.monotonic_ns()
        await unless_busy(lambda: runtime.start(handle, ctx))
        live = await unless_busy(lambda: runtime.session_finalization(handle, ctx))
        after = ctx.clock.monotonic_ns()
        running = await runtime.entry(key)
        assert isinstance(running, Running)
        assert not recorded_exited(NativeIdentityReader(), running.runner)
        repeated_live = await runtime.session_finalization(handle, ctx)
        ordinary = await runtime.session_observation(handle, ctx)
        payload = (path / RESULT_NAME).read_bytes()
        sibling = (path / FINALIZATION_NAME).read_bytes()
        log = journal_events(attempt(local) / "journal.jsonl")
        await unless_busy(lambda: runtime.quiescence(handle, ctx))
        await until(lambda: recorded_exited(NativeIdentityReader(), running.runner))
        replay = await runtime.session_finalization(handle, ctx, receipt=live.receipt)
        unchanged = (
            (path / RESULT_NAME).read_bytes(),
            (path / FINALIZATION_NAME).read_bytes(),
        )
        await runtime.release(handle, ctx)
        released = await protocol_error(
            runtime.session_finalization(handle, ctx, receipt=live.receipt)
        )

    (row,) = live.observation.result.usage
    (denial,) = live.observation.result.denials.items
    assert live.observation == ordinary
    assert live.observation.result.usage_coverage.completeness == "complete"
    assert (
        row.observation_id,
        row.observation_sequence,
        row.input_tokens,
        row.output_tokens,
    ) == ("observation-1", 1, 11, 7)
    assert live.observation.result.harness == "fake"
    assert request_value["harness"] == "claude"
    assert live.observation.result.turns == 1
    assert live.observation.result.stop_reason == "completed"
    assert live.observation.result.denials.total == 1
    assert live.observation.result.denials_complete
    assert (denial.tool, denial.source, denial.code, denial.pattern) == (
        "Read",
        "policy",
        "denied",
        "node.deny.0",
    )
    assert all(event.kind != "tool_result" for event in log)
    assert live.facts.capture == "unavailable"
    assert (live.facts.implementation.name, live.facts.implementation.version) == (
        "fake",
        "fake-1",
    )
    assert live.facts.price_table_id == TESTING_PRICE_TABLE.id
    assert 0 <= live.facts.duration_ms <= (after - before) // 1_000_000
    assert (live.facts.attempt_id, live.facts.execution_domain_id) == (
        key.attempt_id,
        key.execution_domain_id,
    )
    assert (live.facts.submitter, live.facts.supervisor, live.facts.request_digest) == (
        running.submitter,
        running.runner,
        running.request_digest,
    )
    assert live.facts.session_spec_digest == digest_of(
        canonical_bytes(spec.model_dump(mode="json"))
    )
    assert unchanged == (payload, sibling)
    assert live.receipt.references.checked_result.digest == digest_of(payload)
    assert live.receipt.references.finalization.digest == digest_of(sibling)
    assert repeated_live.receipt is live.receipt
    assert replay == live
    assert not path.exists()
    assert released.code == "attempt_retired"


async def read_finalization_as_observer(
    path: str, runner: ProcessIdentity, executor: TransitionExecutor, _base: Path
) -> object:
    return await observe_finalization(
        path,
        runner,
        "dispatcher-2",
        kernel_source(NativeIdentityReader()),
        executor,
        SystemClock(),
        "finalization-1",
    )


@pytest.mark.asyncio
async def test_agent_session_finalization_requires_original_live_receipt(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path / "original", kora_capture) as local:
        runtime, ctx = local.runtime, local.ctx
        handle = await local.run_agent("attempt-1", completed_script())
        live = await unless_busy(lambda: runtime.session_finalization(handle, ctx))
        attempt_path = attempt(local)
        sibling = attempt_path / "control" / RESULT_DIRECTORY / FINALIZATION_NAME
        other_handle = await local.run_agent("attempt-2", completed_script())
        wrong_origins = (
            live.facts.origin().model_copy(update={"attempt_id": "different-attempt"}),
            live.facts.origin().model_copy(
                update={"execution_domain_id": "different-domain"}
            ),
            live.facts.origin().model_copy(
                update={"request_digest": "sha256:" + "0" * 64}
            ),
            live.facts.origin().model_copy(
                update={
                    "submitter": live.facts.submitter.model_copy(
                        update={"dispatcher_id": "different-dispatcher"}
                    )
                }
            ),
            live.facts.origin().model_copy(
                update={"supervisor": live.facts.submitter.process}
            ),
        )

        anchor = open_local_directory(attempt_path)
        try:
            wrong_sources = tuple(
                code_of_call(
                    partial(
                        sealed_finalization, anchor, live.receipt.references, origin
                    )
                )
                for origin in wrong_origins
            )
        finally:
            anchor.close()
        foreign = await protocol_error(
            runtime.session_finalization(other_handle, ctx, receipt=live.receipt)
        )
        await unless_busy(lambda: runtime.quiescence(handle, ctx))
        entry = completed_entry(runtime)
        await until(lambda: recorded_exited(NativeIdentityReader(), entry.runner))
        premature = await protocol_error(runtime.session_finalization(handle, ctx))
        altered = replace(
            live.receipt,
            references=live.receipt.references.model_copy(
                update={"finalization": live.receipt.references.checked_result}
            ),
        )
        foreign_owner = await protocol_error(
            runtime.session_finalization(handle, ctx, receipt=altered)
        )
        tampered(sibling)
        damaged = await protocol_error(
            runtime.session_finalization(handle, ctx, receipt=live.receipt)
        )
        legacy = await runtime.session_observation(handle, ctx)
        await runtime.release(handle, ctx)
    observer = await observational_refusal(tmp_path, read_finalization_as_observer)

    assert wrong_sources == ("execution_unauthorized",) * len(wrong_origins)
    assert foreign.code == foreign_owner.code == observer == "execution_unauthorized"
    assert premature.code == "session_unobserved"
    assert damaged.code == "integrity_error"
    assert legacy == live.observation


@pytest.mark.parametrize("with_deadline", [False, True])
def test_agent_admission_accepts_the_supported_shape(with_deadline: bool) -> None:
    work = detached_workload(
        {"deadline": TypeAdapter(ExecutionDeadline).dump_python(DEADLINE, mode="json")}
        if with_deadline
        else {}
    )

    admitted = agent_admission(work)

    assert isinstance(admitted, Admitted)


@pytest.mark.parametrize("field", sorted(REFUSALS))
@pytest.mark.asyncio
async def test_agent_admission_refuses_unsupported_fields(
    field: str, tmp_path: Path, kora_capture: Capture
) -> None:
    case = REFUSALS[field]
    sources = AgentSources(ProductionResolver(), RefusingPolicies())
    attempt = private_directory(tmp_path.resolve(), "command")
    directory = open_local_directory(attempt)
    command = ReapedSession(
        directory,
        str(attempt / "candidate"),
        SecretScope(kora_capture.diagnostics),
        SystemClock(),
        kora_capture.diagnostics.logger(COMPONENT),
    )
    try:
        command_code = (
            case.code
            if case.command is None
            else await refused_start(command, command_document(case.command))
        )
    finally:
        await command.stop()
        directory.close()

    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        agent_attempt,
    ):
        agent_code = await refused_start(session, detached_workload(case.agent))
        repeated = await refused_start(session, detached_workload(case.agent))
        status = session.status()
        unobserved = refusal_of(lambda: session.session_observation(SUBMITTER))
    events = agent_events(kora_capture)

    assert agent_code == case.code
    assert repeated == case.code
    assert command_code == case.code
    assert status == ("starting", "preparation", None)
    assert unobserved == ("session_unobserved", False)
    assert not (agent_attempt / "journal.jsonl").exists()
    assert events == [{"level": "WARNING", "outcome": "refused"}] * 2


def test_attempt_token_refuses_fifo_without_waiting(tmp_path: Path) -> None:
    attempt = private_directory(tmp_path.resolve(), "attempt")
    token = attempt / "attempt.token"
    os.mkfifo(token, 0o600)
    program = (
        "import sys\n"
        "from pathlib import Path\n"
        "from kora.plugins.runtime.local.command import attempt_token\n"
        "from kora.protocols.secret_value import SecretScope\n"
        "from kora.runner.filesystem import DirectoryAnchor, FilesystemError\n"
        "anchor = DirectoryAnchor.open_path(Path(sys.argv[1]))\n"
        "scope = SecretScope(None)\n"
        "try:\n"
        "    try:\n"
        "        attempt_token(anchor, scope, 'launch_rejected')\n"
        "    except FilesystemError:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError('FIFO token was admitted')\n"
        "finally:\n"
        "    scope.release()\n"
        "    anchor.close()\n"
    )

    result = subprocess.run(
        [sys.executable, "-I", "-c", program, str(attempt)],
        check=True,
        capture_output=True,
        timeout=5,
    )

    assert result.stdout == b""
    assert result.stderr == b""
    assert token.is_fifo()


@pytest.mark.parametrize("refusal", ["socket", "token", "placement"])
@pytest.mark.asyncio
async def test_agent_session_refuses_unpreparable_launches(
    refusal: str, tmp_path: Path, kora_capture: Capture
) -> None:
    sources = AgentSources(ProductionResolver(), AllowDenyPolicies())
    work = detached_workload({})
    async with agent_session(
        tmp_path, kora_capture, sources, SystemClock(), bind_socket=refusal != "socket"
    ) as (session, attempt):
        if refusal == "token":
            token = attempt / "attempt.token"
            token.write_text("malformed")
            token.chmod(0o600)
        if refusal == "placement":
            (attempt / "harness").mkdir(mode=0o700)
        session.accept(SUBMITTER, None, work)

        first = await protocol_error(
            unless_busy(
                lambda: asyncio.to_thread(
                    session.supervise, SUBMITTER, False, work, lambda: None
                )
            )
        )
        repeated = await protocol_error(
            asyncio.to_thread(session.supervise, SUBMITTER, False, work, lambda: None)
        )
        unobserved = refusal_of(lambda: session.session_observation(SUBMITTER))

        assert (first.code, first.retryable) == ("launch_rejected", False)
        assert (repeated.code, repeated.retryable) == ("launch_rejected", False)
        assert unobserved == ("session_unobserved", False)
        assert not (attempt / "control" / "launch").exists()
        if refusal == "placement":
            assert tuple((attempt / "harness").iterdir()) == ()
        else:
            assert not (attempt / "harness").exists()
        if refusal == "token":
            assert (attempt / "attempt.token").read_text() == "malformed"
        else:
            assert not (attempt / "attempt.token").exists()


@pytest.mark.parametrize("refusal", ["workspace", "policy"])
@pytest.mark.asyncio
async def test_agent_final_refusals_settle_the_observation(
    refusal: str, tmp_path: Path, kora_capture: Capture
) -> None:
    sources = AgentSources(ProductionResolver(), RefusingPolicies())
    changes: dict[str, object] = (
        {"checkout": step_plan("import sys; sys.exit(3)")}
        if refusal == "workspace"
        else {}
    )
    work = detached_workload(changes)
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        attempt,
    ):
        session.accept(SUBMITTER, None, work)
        first = await protocol_error(
            unless_busy(
                lambda: asyncio.to_thread(
                    session.supervise, SUBMITTER, False, work, lambda: None
                )
            )
        )
        repeated = await protocol_error(
            asyncio.to_thread(session.supervise, SUBMITTER, False, work, lambda: None)
        )
        unobserved = refusal_of(lambda: session.session_observation(SUBMITTER))
        unsettled = refusal_of(session.first_closure_ready)
    recorded = kinds(attempt / "journal.jsonl")

    expected = (
        "workspace_failed" if refusal == "workspace" else "workload_kind_unavailable"
    )
    assert (first.code, first.retryable) == (expected, False)
    assert repeated.code == expected
    assert unobserved == ("session_unobserved", False)
    assert unsettled == ("workload_unsettled", False)
    assert "runner.session_spec" not in recorded


@pytest.mark.asyncio
async def test_agent_session_stop_is_immediate(
    tmp_path: Path, kora_capture: Capture
) -> None:
    source = script([turn("m1"), PAUSE], on_interrupt="ignore")
    resolver = FakeResolver(source, context_for(kora_capture))
    clock = GatedClock()
    sources = AgentSources(resolver, AllowDenyPolicies())
    work = detached_workload({})
    async with agent_session(tmp_path, kora_capture, sources, clock) as (
        session,
        attempt,
    ):
        session.accept(SUBMITTER, None, work)
        await unless_busy(
            lambda: asyncio.to_thread(
                session.supervise, SUBMITTER, False, work, lambda: None
            )
        )
        await source.paused.wait()
        running = session.status()

        session.fence()
        session.close_journal()
        await session.stop()

        status = session.status()
        completion = session.completion()
        reference = session.result_reference()
        unobserved = code_of_call(lambda: session.session_observation(SUBMITTER))
    recorded = kinds(attempt / "journal.jsonl")
    events = agent_events(kora_capture)

    assert running == ("running", "execution", None)
    assert resolver.adapters[0].killed.is_set()
    assert INTERRUPT_GRACE_NS not in clock.deadlines
    assert status == ("exited", "failed", 1)
    assert completion is Completion.COMPLETE
    assert reference is None
    assert unobserved == "session_unobserved"
    assert recorded[:2] == ["runner.workspace_prepared", "runner.session_spec"]
    assert "runner.session_result" not in recorded
    assert "runner.session_failed" not in recorded
    assert journal_threads_exited()
    assert writer_threads_exited()
    assert events[-1] == {"level": "INFO", "outcome": "started"}


@pytest.mark.asyncio
async def test_agent_session_revokes_pending_launch_before_waiting_for_its_host(
    tmp_path: Path, kora_capture: Capture
) -> None:
    source = script([turn("m1"), PAUSE], on_interrupt="ignore")
    resolver = FakeResolver(source, context_for(kora_capture), deaf=True)
    clock = GatedClock()
    target = tmp_path.resolve() / "sdk-target"
    executable = b"#!/bin/sh\nexit 0\n"
    target.write_bytes(executable)
    target.chmod(0o500)
    binary = ExpectedBinary(
        target, hashlib.sha256(executable).hexdigest(), len(executable)
    )
    sources = AgentSources(resolver, AllowDenyPolicies(), binary=binary)
    work = detached_workload({})
    async with agent_session(tmp_path, kora_capture, sources, clock) as (
        session,
        attempt,
    ):
        stopping: asyncio.Task[None] | None = None
        try:
            session.accept(SUBMITTER, None, work)
            await unless_busy(
                lambda: asyncio.to_thread(
                    session.supervise, SUBMITTER, False, work, lambda: None
                )
            )
            await asyncio.wait_for(source.paused.wait(), CONDITION_SECONDS)
            launches = session.launches()
            assert launches is not None
            launch = await launches.allocate(LaunchInputs({}, attempt / "candidate"))
            await asyncio.wait_for(clock.requested(launch.deadline), CONDITION_SECONDS)
            await clock.advance_to(1)

            stopping = asyncio.create_task(session.stop())
            await asyncio.wait_for(
                clock.requested(clock.monotonic_ns() + STOP_DEADLINE_NS),
                CONDITION_SECONDS,
            )
            host_waiting = not stopping.done()
            table_closed = launches.directory.closed
            launch_revoked = (
                launch.capability is None and not launch.cli_path.parent.exists()
            )
            launch_ended = launch.result.done()
            placements_retained = all(
                path.is_dir() for path in launches.placements.values()
            )
            scope_retained = bool(launches.token.reveal())
        finally:
            for adapter in resolver.adapters:
                adapter.killed.set()
            if stopping is not None:
                await asyncio.wait_for(stopping, CONDITION_SECONDS)
        outcome = await launch.ended()

    assert host_waiting
    assert table_closed
    assert launch_revoked
    assert launch_ended
    assert placements_retained
    assert scope_retained
    assert outcome.cause == "launch_failed"
    assert launches.pending == {}
    assert launch.timer.cancelled()
    assert not launches.path.exists()
    assert not (attempt / "harness").exists()
    with pytest.raises(SecretRevealRefused):
        launches.token.reveal()
    assert session.completion() is Completion.COMPLETE
    assert session.result_reference() is None
    assert journal_threads_exited()
    assert writer_threads_exited()


async def start_detached_agent(session: AgentSession, work: Workload) -> None:
    session.accept(SUBMITTER, None, work)
    await unless_busy(
        lambda: asyncio.to_thread(
            session.supervise, SUBMITTER, False, work, lambda: None
        )
    )


async def finished_agent(session: AgentSession) -> None:
    await until(lambda: session.completion() is Completion.COMPLETE)


class HeldSessionResult:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.thread: threading.Thread | None = None

    def __call__(
        self, result: SessionObservation, forms: tuple[str, ...], stop: threading.Event
    ) -> PreparedObservation:
        self.thread = threading.current_thread()
        self.entered.set()
        if not self.release.wait(CONDITION_SECONDS):
            raise TimeoutError("the held preparation was not released")
        return prepare_observation(result, forms, stop)


@pytest.mark.asyncio
async def test_agent_first_closure_waits_for_finished_session(
    tmp_path: Path, kora_capture: Capture
) -> None:
    source = GatedScript(script([turn("first"), result()]))
    held = HeldSessionResult()
    target = tmp_path.resolve() / "sdk-target"
    executable = b"#!/bin/sh\nexit 0\n"
    target.write_bytes(executable)
    target.chmod(0o500)
    binary = ExpectedBinary(
        target, hashlib.sha256(executable).hexdigest(), len(executable)
    )
    sources = AgentSources(
        FakeResolver(source, context_for(kora_capture)),
        AllowDenyPolicies(),
        binary=binary,
    )
    registry = kora_capture.diagnostics.registry
    baseline = registry.count(), registry.retained_bytes()

    async with agent_session(
        tmp_path, kora_capture, sources, SystemClock(), prepare_result=held
    ) as (session, attempt):
        try:
            await start_detached_agent(session, detached_workload({}))
            await until(source.entered.is_set)
            launches = session.launches()
            assert launches is not None
            launch = await launches.allocate(LaunchInputs({}, attempt / "candidate"))
            source.release.set()
            await until(held.entered.is_set)
            busy = await asyncio.to_thread(refusal_of, session.first_closure_ready)
            held_registrations = registry.count(), registry.retained_bytes()
            launch_owned = not launch.result.done() and launch.cli_path.exists()
        finally:
            source.release.set()
            held.release.set()
        await finished_agent(session)
        session.first_closure_ready()

        assert busy == ("workload_busy", True)
        assert launch_owned
        assert all(
            held_value > value
            for held_value, value in zip(held_registrations, baseline, strict=True)
        )
        assert launch.result.done()
        assert launch.result.result().cause == "launch_failed"
        assert not launches.pending
        assert launches.directory.closed
        assert not launch.cli_path.parent.exists()
        assert not (attempt / "harness").exists()
        assert held.thread is not None
        assert not held.thread.is_alive()
        assert (registry.count(), registry.retained_bytes()) == baseline
        with pytest.raises(SecretRevealRefused):
            launches.token.reveal()
        recorded = kinds(attempt / "journal.jsonl")
        assert recorded.index("turn") < recorded.index("runner.session_result")
        await asyncio.to_thread(session.first_closure_ready, retry=True)


class UnconfirmedHarness(FakeHarness):
    def __init__(
        self, source: ScriptSource, scope: CallScope, ctx: ProtocolContext
    ) -> None:
        super().__init__(source, scope, ctx)
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release = asyncio.Event()
        self.ended = asyncio.Event()
        self.task: asyncio.Task[object] | None = None

    def kill(self) -> None:
        return None

    async def run(
        self,
        spec: SessionSpec,
        policy: PolicyClient,
        sink: EventSink,
        launches: LaunchContext,
    ) -> SessionResult:
        self.task = asyncio.current_task()
        sink.emit("turn", {"message_id": "held", "truncated": False})
        self.entered.set()
        try:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                await self.release.wait()
            raise KoraProtocolError("kill_unconfirmed", "fixture refusal", False, {})
        finally:
            self.ended.set()


@pytest.mark.asyncio
async def test_agent_first_closure_refuses_unconfirmed_kill(
    tmp_path: Path, kora_capture: Capture
) -> None:
    resolver = FakeResolver(
        script([]), context_for(kora_capture), adapter_type=UnconfirmedHarness
    )
    sources = AgentSources(resolver, AllowDenyPolicies())
    work = detached_workload(
        {"limits": {"max_events": 1, "stall_after_us": "900000000"}}
    )
    clock = SteppedClock()
    kill_due = INTERRUPT_GRACE_NS + KILL_SETTLE_NS
    cancel_due = kill_due + CANCEL_SETTLE_NS

    async with agent_session(tmp_path, kora_capture, sources, clock) as (
        session,
        attempt,
    ):
        await start_detached_agent(session, work)
        adapter = resolver.adapters[0]
        assert isinstance(adapter, UnconfirmedHarness)
        try:
            await until(adapter.entered.is_set)
            for deadline in (INTERRUPT_GRACE_NS, kill_due, cancel_due):
                await asyncio.wait_for(clock.requested(deadline), CONDITION_SECONDS)
                await clock.advance_to(deadline)
            await finished_agent(session)
            error = (
                refusal_of(session.first_closure_ready),
                refusal_of(partial(session.first_closure_ready, retry=True)),
            )
            ended_at_refusal = adapter.ended.is_set()
            reference = session.session_observation(SUBMITTER)
            control = open_local_directory(attempt / "control")
            try:
                observation = read_observation(
                    control,
                    ResultFile(reference.name, reference.size, reference.digest),
                )
            finally:
                control.close()
        finally:
            adapter.release.set()
            await until(adapter.ended.is_set)

    assert adapter.cancelled.is_set()
    assert not ended_at_refusal
    assert error == (("workload_unsettled", False),) * 2
    assert isinstance(observation, SessionFailedObservation)
    assert observation.code == "kill_unconfirmed"
    assert session.completion() is Completion.COMPLETE
    assert session.result_work_settled()
    assert not (attempt / "control" / "launch").exists()
    assert journal_threads_exited()
    assert writer_threads_exited()


@pytest.mark.asyncio
@pytest.mark.parametrize("process_exit", [False, True], ids=["live", "process-exit"])
async def test_agent_session_retains_registrations_through_adapter_cleanup(
    tmp_path: Path, kora_capture: Capture, process_exit: bool
) -> None:
    resolver = FakeResolver(
        script([]), context_for(kora_capture), adapter_type=UnconfirmedHarness
    )
    sources = AgentSources(resolver, AllowDenyPolicies())
    clock = SteppedClock()
    registry = kora_capture.diagnostics.registry
    baseline = registry.count(), registry.retained_bytes()

    async with agent_session(tmp_path, kora_capture, sources, clock) as (session, _):
        await start_detached_agent(session, detached_workload({}))
        adapter = resolver.adapters[0]
        assert isinstance(adapter, UnconfirmedHarness)
        stopping: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(adapter.entered.wait(), CONDITION_SECONDS)
            active = registry.count(), registry.retained_bytes()

            stopping = asyncio.create_task(session.stop())
            for deadline in (KILL_SETTLE_NS, KILL_SETTLE_NS + CANCEL_SETTLE_NS):
                await asyncio.wait_for(clock.requested(deadline), CONDITION_SECONDS)
                await clock.advance_to(deadline)
            await asyncio.wait_for(asyncio.shield(stopping), CONDITION_SECONDS)
            after_stop = registry.count(), registry.retained_bytes()
            await asyncio.wait_for(session.stop(), CONDITION_SECONDS)
            after_repeat = registry.count(), registry.retained_bytes()
            adapter_still_running = not adapter.ended.is_set()
            if process_exit:
                session.retain_scope_for_process_exit()
        finally:
            adapter.release.set()
            if adapter.task is not None:
                await asyncio.wait_for(
                    asyncio.gather(adapter.task, return_exceptions=True),
                    CONDITION_SECONDS,
                )
            if stopping is not None:
                await asyncio.wait_for(asyncio.shield(stopping), CONDITION_SECONDS)
        after_adapter = registry.count(), registry.retained_bytes()

    assert active[0] > baseline[0]
    assert active[1] > baseline[1]
    assert adapter.cancelled.is_set()
    assert adapter_still_running
    assert after_stop == after_repeat == active
    assert adapter.ended.is_set()
    assert after_adapter == (active if process_exit else baseline)


class AdapterReportedUnconfirmed(FakeHarness):
    async def run(
        self,
        spec: SessionSpec,
        policy: PolicyClient,
        sink: EventSink,
        launches: LaunchContext,
    ) -> SessionResult:
        raise KoraProtocolError("kill_unconfirmed", "fixture refusal", False, {})


@pytest.mark.asyncio
async def test_agent_first_closure_accepts_adapter_kill_unconfirmed(
    tmp_path: Path, kora_capture: Capture
) -> None:
    resolver = FakeResolver(
        script([]), context_for(kora_capture), adapter_type=AdapterReportedUnconfirmed
    )
    sources = AgentSources(resolver, AllowDenyPolicies())
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        attempt,
    ):
        await start_detached_agent(session, detached_workload({}))
        await finished_agent(session)

        session.first_closure_ready()

        assert "runner.session_failed" in kinds(attempt / "journal.jsonl")


class FailedSupervisionHarness(FakeHarness):
    async def run(
        self,
        spec: SessionSpec,
        policy: PolicyClient,
        sink: EventSink,
        launches: LaunchContext,
    ) -> SessionResult:
        raise ValueError("supervision failed")


@pytest.mark.asyncio
async def test_agent_first_closure_refuses_failed_supervision(
    tmp_path: Path, kora_capture: Capture
) -> None:
    resolver = FakeResolver(
        script([]), context_for(kora_capture), adapter_type=FailedSupervisionHarness
    )
    sources = AgentSources(resolver, AllowDenyPolicies())
    async with agent_session(
        tmp_path,
        kora_capture,
        sources,
        SystemClock(),
        stop_error=(ValueError, "supervision failed"),
    ) as (session, attempt):
        await start_detached_agent(session, detached_workload({}))
        await finished_agent(session)

        refusal = refusal_of(session.first_closure_ready)

        assert refusal == ("workload_unsettled", False)
        assert not (attempt / "control" / "launch").exists()
        assert not (attempt / "harness").exists()


@pytest.mark.asyncio
async def test_agent_first_closure_refuses_failed_launch_cleanup(
    tmp_path: Path, kora_capture: Capture
) -> None:
    source = GatedScript(script([result()]))
    sources = AgentSources(
        FakeResolver(source, context_for(kora_capture)), AllowDenyPolicies()
    )
    async with agent_session(
        tmp_path,
        kora_capture,
        sources,
        SystemClock(),
        stop_error=(FilesystemError, "launch_cleanup_incomplete"),
    ) as (session, attempt):
        await start_detached_agent(session, detached_workload({}))
        await until(source.entered.is_set)
        blocked = attempt / "control" / "launch" / "blocked"
        blocked.mkdir(mode=0o700)
        blocked.chmod(0)
        try:
            source.release.set()
            await finished_agent(session)
            refusal = refusal_of(session.first_closure_ready)

            assert refusal == ("workload_unsettled", False)
            assert blocked.is_dir()
            assert "runner.session_result" in kinds(attempt / "journal.jsonl")
        finally:
            blocked.chmod(0o700)


@pytest.mark.asyncio
async def test_agent_first_closure_refuses_failed_start(
    tmp_path: Path, kora_capture: Capture
) -> None:
    sources = AgentSources(ProductionResolver(), AllowDenyPolicies())
    async with agent_session(
        tmp_path, kora_capture, sources, SystemClock(), bind_socket=False
    ) as (session, _):
        start = await protocol_error(
            start_detached_agent(session, detached_workload({}))
        )

        with pytest.raises(KoraProtocolError) as denied:
            session.first_closure_ready()

        assert start.code == "launch_rejected"
        assert denied.value.code == "workload_unsettled"
        assert not denied.value.retryable
        assert denied.value.details == {}


@pytest.mark.asyncio
async def test_agent_first_closure_journal_closed_takes_precedence(
    tmp_path: Path, kora_capture: Capture
) -> None:
    sources = AgentSources(ProductionResolver(), AllowDenyPolicies())
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        _,
    ):
        idle = refusal_of(session.first_closure_ready)
        session.fence()
        fenced = refusal_of(session.first_closure_ready)
        session.close_journal()

        closed = refusal_of(session.first_closure_ready)

        assert idle == ("workload_busy", True)
        assert fenced == ("workload_unsettled", False)
        assert closed == ("journal_unavailable", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["late", "halted"])
async def test_agent_host_first_closure_refuses_unconfirmed_journal(
    tmp_path: Path, kora_capture: Capture, status: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    held = HeldWriter(journal=world.journal)
    writer = held if status == "late" else JournalProxy(world.journal, "turn", "fail")
    clock = world.clock
    host = world.host(world.resolver(script([turn("first"), result()])), journal=writer)
    try:
        host.start(world.workload(), world.workspace())
        if status == "late":
            await until(held.entered.is_set)
            await asyncio.wait_for(clock.requested(SYNC_DEADLINE_NS), CONDITION_SECONDS)
            await clock.advance_to(SYNC_DEADLINE_NS)
            held.gate.set()

        await asyncio.wait_for(host.finished(), CONDITION_SECONDS)

        assert not host.first_closure_settled()
        assert not world.journal.closed
        observation = host.observation()
        assert isinstance(observation, SessionResultObservation)
        assert observation.journal_complete is (status == "late")
    finally:
        held.gate.set()
        try:
            await asyncio.wait_for(host.stop(), CONDITION_SECONDS)
        finally:
            world.close()


@pytest.mark.asyncio
async def test_agent_first_closure_accepts_journal_gap(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    writer = HeldWriter(journal=world.journal)
    clock = world.clock
    source = GatedScript(script([result()]))
    resolver = FakeResolver(
        source, context_for(kora_capture), adapter_type=ObservedFakeHarness
    )
    host = world.host(resolver, journal=writer)
    turn_data: JsonObject = {"message_id": "held", "truncated": False}
    try:
        host.start(world.workload(), world.workspace())
        await until(source.entered.is_set)
        adapter = resolver.adapters[0]
        assert isinstance(adapter, ObservedFakeHarness)
        sink = adapter.runner_sink
        assert sink is not None
        sink.emit("turn", turn_data)
        await clock.advance_to(BATCH_WINDOW_NS)
        await until(writer.entered.is_set)
        for _ in range(QUEUE_RECORDS):
            sink.emit("turn", turn_data)

        source.release.set()
        await asyncio.wait_for(
            clock.requested(clock.monotonic_ns() + SYNC_DEADLINE_NS), CONDITION_SECONDS
        )
        writer.gate.set()
        await asyncio.wait_for(host.finished(), CONDITION_SECONDS)

        assert host.first_closure_settled()
        observation = host.observation()
        assert isinstance(observation, SessionResultObservation)
        assert not observation.journal_complete
        assert sink.omitted() == 1
        assert "runner.journal_gap" in world.kinds()
    finally:
        writer.gate.set()
        source.release.set()
        try:
            await asyncio.wait_for(host.stop(), CONDITION_SECONDS)
        finally:
            world.close()


@pytest.mark.asyncio
async def test_production_runner_refuses_fake(
    tmp_path: Path, kora_capture: Capture
) -> None:
    resolver = ProductionResolver()
    workspace = WorkspaceRef(
        attempt_id="attempt-1",
        root=str(tmp_path),
        repo="/repository",
        commit=FAKE_COMMIT,
        base_commit=FAKE_COMMIT,
        branch=None,
    )
    resolved = {
        name: code_of_call(
            lambda name=name: resolver.resolve(
                AgentExecution.model_validate(execution(harness=name)), workspace
            )
        )
        for name in ("fake", "claude", "codex")
    }
    policy = code_of_call(
        lambda: RefusingPolicies().policy(
            AgentExecution.model_validate(execution(harness="fake"))
        )
    )
    async with agent_runtime(tmp_path, kora_capture, None) as (runtime, ctx, root):
        handle = await runtime.submit(agent_workload(runtime, "fake"), ctx)

        buffer = b"{}"
        before = await protocol_error(
            runtime.transfer_in(handle, script_item(buffer), script_chunks(buffer), ctx)
        )
        refused = await protocol_error(unless_busy(lambda: runtime.start(handle, ctx)))
        after = await protocol_error(
            runtime.transfer_in(handle, script_item(buffer), script_chunks(buffer), ctx)
        )
        observation = await protocol_error(runtime.session_observation(handle, ctx))
        recorded = journal(root, runtime)
        result = result_file(root, runtime)
        log = attempt_directory(root, runtime, "attempt-1") / "runner.log"
        runner_events = [
            (record.get("event"), record.get("outcome"))
            for record in map(json.loads, log.read_text().splitlines())
        ]

    assert dict(resolver.hosted) == {}
    assert resolved == {
        "fake": "workload_kind_unavailable",
        "claude": "workload_kind_unavailable",
        "codex": "workload_kind_unavailable",
    }
    assert before.code == after.code == "workload_kind_unavailable"
    assert not (result.parent.parent / "script").exists()
    assert policy == "workload_kind_unavailable"
    assert refused.code == "workload_kind_unavailable"
    assert observation.code == "session_unobserved"
    assert recorded == ["runner.workspace_prepared"]
    assert ("runtime.local.agent", "refused") in runner_events
    assert all(event != "runner.agent.session_started" for event, _ in runner_events)
    assert all(event != "runtime.local.transfer" for event, _ in runner_events)
    assert not result.exists()
    assert os.path.exists(result.parent.parent)


@pytest.mark.asyncio
async def test_fake_harness_reads_only_its_script_oversize_declared(
    tmp_path: Path, kora_capture: Capture
) -> None:
    sources = compose_sources(
        kora_capture.diagnostics, InstallationConfiguration.empty()
    )
    item = script_item(b"{}").model_copy(update={"size": SCRIPT_LIMIT + 1})
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        attempt,
    ):
        session.accept(SUBMITTER, None, detached_workload({}))

        refusal = refusal_of(lambda: session.decide_transfer(SUBMITTER, False, item))

        assert refusal == ("transfer_refused", False)
        assert not (attempt / "control/script").exists()
        assert not (attempt / "journal.jsonl").exists()


@pytest.mark.parametrize("phase", ["before", "after", "fenced"])
@pytest.mark.asyncio
async def test_production_runner_refuses_fake_transfer(
    phase: str, tmp_path: Path, kora_capture: Capture
) -> None:
    sources = AgentSources(ProductionResolver(), RefusingPolicies())
    work = detached_workload({})
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        attempt,
    ):
        session.accept(SUBMITTER, None, work)
        if phase == "after":
            await protocol_error(
                unless_busy(
                    lambda: asyncio.to_thread(
                        session.supervise, SUBMITTER, False, work, lambda: None
                    )
                )
            )
        elif phase == "fenced":
            session.fence_transfer()
        item = script_item(b"{}")

        refusal = refusal_of(lambda: session.decide_transfer(SUBMITTER, False, item))

        assert refusal == ("workload_kind_unavailable", False)
        assert not (attempt / "control/script").exists()


@pytest.mark.asyncio
async def test_fake_harness_reads_only_its_script_during_checkout(
    tmp_path: Path, kora_capture: Capture
) -> None:
    gate = tmp_path / "checkout-gate"
    os.mkfifo(gate, 0o600)
    async with agent_runtime(tmp_path, kora_capture, runner_command()) as (
        runtime,
        ctx,
        root,
    ):
        work = changed(
            agent_workload(runtime),
            {
                "checkout": step_plan(
                    f"from pathlib import Path; Path({str(gate)!r}).read_bytes(); "
                    f"print({FAKE_COMMIT!r})"
                )
            },
        )
        handle = await runtime.submit(work, ctx)
        buffer = FakeScript.model_validate(
            {
                "end": "completed",
                "on_interrupt": "acknowledge",
                "steps": [{"kind": "result", "status": "success"}],
            }
        ).serialise()

        await runtime.transfer_in(
            handle, script_item(buffer), script_chunks(buffer), ctx
        )
        before = journal(root, runtime)
        await asyncio.to_thread(gate.write_bytes, b"go")
        await unless_busy(lambda: runtime.start(handle, ctx))
        observation = await sealed(runtime, handle, ctx)

        assert before == ["transfer.materialised"]
        assert isinstance(observation, SessionResultObservation)
        assert observation.result.stop_reason == "completed"


@pytest.mark.asyncio
async def test_script_transfer_expiry_before_commit_allows_retry(
    tmp_path: Path, kora_capture: Capture
) -> None:
    sources = compose_sources(
        kora_capture.diagnostics, InstallationConfiguration.empty()
    )
    buffer = completed_script().serialise()
    item = script_item(buffer)
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        attempt,
    ):
        session.accept(SUBMITTER, None, detached_workload({}))
        placed = attempt / "control/script/script.json"
        incoming = session.open_incoming()
        os.write(incoming.descriptor, buffer)

        def authorize() -> None:
            if placed.exists():
                raise ChannelError(ChannelFailure.DEADLINE)

        try:
            with pytest.raises(ChannelError) as expired:
                session.finish_incoming(incoming, item, item.sha256, authorize)
        finally:
            session.discard_incoming(incoming)
            session.end_transfer()
        retained = placed.exists()
        before = (
            journal_events(attempt / "journal.jsonl")
            if (attempt / "journal.jsonl").exists()
            else ()
        )
        decision = session.decide_transfer(SUBMITTER, False, item)
        retry = session.open_incoming()
        try:
            os.write(retry.descriptor, buffer)
            session.finish_incoming(retry, item, item.sha256, lambda: None)
        finally:
            session.discard_incoming(retry)
            session.end_transfer()
        records = journal_events(attempt / "journal.jsonl")

        assert expired.value.reason is ChannelFailure.DEADLINE
        assert not retained
        assert all(record.kind != "transfer.materialised" for record in before)
        assert decision == "write"
        assert placed.read_bytes() == buffer
        assert [
            record.data for record in records if record.kind == "transfer.materialised"
        ] == [{"name": item.name, "size": item.size, "sha256": item.sha256}]


@pytest.mark.asyncio
async def test_script_transfer_replaces_stale_incoming(
    tmp_path: Path, kora_capture: Capture
) -> None:
    sources = compose_sources(
        kora_capture.diagnostics, InstallationConfiguration.empty()
    )
    async with agent_session(tmp_path, kora_capture, sources, SystemClock()) as (
        session,
        attempt,
    ):
        directory = attempt / "control/script"
        directory.parent.mkdir(mode=0o700)
        directory.mkdir(mode=0o700)
        (directory / ".incoming").write_bytes(b"stale")

        incoming = session.open_incoming()
        try:
            content = os.pread(incoming.descriptor, 6, 0)
        finally:
            session.discard_incoming(incoming)

        assert content == b""
        assert not (directory / ".incoming").exists()


@pytest.mark.parametrize("configured_policy", [False, True])
@pytest.mark.asyncio
async def test_production_runner_selects_installation_policy_before_resolving(
    configured_policy: bool, tmp_path: Path, kora_capture: Capture
) -> None:
    async with agent_runtime(tmp_path, kora_capture, None) as (runtime, ctx, root):
        installation = root / "runner.json"
        installation.write_text(
            json.dumps(
                {
                    "format": "kora.runner/1",
                    "harness": {},
                    "policy": {"allow_deny": {}} if configured_policy else {},
                }
            )
        )
        installation.chmod(0o600)

        handle = await runtime.submit(agent_workload(runtime), ctx)
        refused = await protocol_error(unless_busy(lambda: runtime.start(handle, ctx)))
        recorded = journal(root, runtime)

    assert refused.code == "workload_kind_unavailable"
    assert refused.retryable is False
    assert recorded == ["runner.workspace_prepared"] + (
        ["runner.session_spec"] if configured_policy else []
    )


@pytest.mark.asyncio
async def test_production_runner_refuses_claude_without_allocating_launch(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with agent_runtime(tmp_path, kora_capture, None) as (runtime, ctx, root):
        installation = root / "runner.json"
        installation.write_text(
            json.dumps(
                {
                    "format": "kora.runner/1",
                    "harness": {
                        "claude": {
                            "credentials": {
                                "ANTHROPIC_API_KEY": "secret://file/ANTHROPIC_API_KEY"
                            }
                        }
                    },
                    "policy": {"allow_deny": {}},
                    "secrets": {
                        "file": {
                            "directory": str(root / "credentials"),
                            "namespace_prefixes": {"local-runner": ["ANTHROPIC_"]},
                        }
                    },
                }
            )
        )
        installation.chmod(0o600)

        handle = await runtime.submit(agent_workload(runtime), ctx)
        refused = await protocol_error(unless_busy(lambda: runtime.start(handle, ctx)))
        repeated = await protocol_error(runtime.start(handle, ctx))
        observation = await protocol_error(runtime.session_observation(handle, ctx))
        recorded = journal(root, runtime)
        attempt = attempt_directory(root, runtime, "attempt-1")
        launch_allocated = (attempt / "control" / "launch").exists()
        placements_retained = (attempt / "harness").exists()
        runner_events = [
            record.get("event")
            for record in map(
                json.loads, (attempt / "runner.log").read_text().splitlines()
            )
        ]

    assert refused.code == repeated.code == "workload_kind_unavailable"
    assert refused.retryable is False
    assert observation.code == "session_unobserved"
    assert recorded == ["runner.workspace_prepared"]
    assert not launch_allocated
    assert not placements_retained
    assert "runner.agent.session_started" not in runner_events
    assert "runtime.local.launcher.ended" not in runner_events
