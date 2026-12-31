import asyncio
import os
import signal
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text, update

from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import ApiError, KoraClient
from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_dispatcher, node_instance, worker
from kora.graph import CompiledGraph, compile_graph
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import (
    CancellationReceipt,
    ResolutionReceipt,
    ResolveRunRequest,
)
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import LoggingSettings
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure
from kora.plugins.harness.codex.personal import PersonalClosure, TurnStage
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.protocols.evidence import EvidenceScope
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.protocols.lifetime import ProcessRegistration, new_operation_id
from kora.protocols.time import SystemClock
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone._startup import (
    personal_state_lock,
    prepare_database,
    prepare_directory,
)
from kora.standalone.personal_exchange import PersonalClient, TurnDelivery
from kora.standalone.personal_recovery import PersonalRecovery
from kora.standalone.personal_service import PersonalService
from kora.standalone.personal_worker import PersonalWorker
from tests.api.personal_mcp import running_worker, tool, tools
from tests.api.support import storage_dir
from tests.cel_eval.isolated import isolated_owner
from tests.cli.process import kora
from tests.client.support import running_app
from tests.protocols.runtime_documents import ATTEMPT, DOMAIN, grant, grant_snapshot
from tests.support.local_peers import identity_of
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

__all__ = ["storage_dir"]

SOURCE = """from pydantic import BaseModel
from kora import Graph
from kora.graph import PARAMS, Constant, Copy, Input, Project, Runtime, node

class Mark(BaseModel):
    marker: str

class Saved(BaseModel):
    marker: str
    epoch: int

@Graph(namespace="default", runtime=Runtime.LOCAL, params=Mark)
def persist() -> None:
    saved = node.transform(
        "saved",
        op=Project([Copy("marker", "src.marker"), Constant("epoch", 48)]),
        inputs=[Input("src", PARAMS)],
        output_schema=Saved,
    )
"""
STEP_NUMBERS = range(1, 7)
STEPS = "".join(
    f"""
    step{step} = node.transform(
        "step{step}",
        op=Project([Copy("marker", "src.marker"), Constant("epoch", {48 + step})]),
        inputs=[Input("src", {"saved" if step == 1 else f"step{step - 1}"}.output)],
        output_schema=Saved,
    )
"""
    for step in STEP_NUMBERS
)


class LeaseClock(SystemClock):
    offset = timedelta()

    def now(self) -> datetime:
        return super().now() + self.offset

    def expire(self) -> None:
        self.offset = timedelta(seconds=121)


async def pause(claim: WorkerClaim, stop: asyncio.Event) -> None:
    sys.stdout.write(claim.attempt_id + "\n")
    sys.stdout.flush()
    await stop.wait()


class PausedWorker(PersonalWorker):
    async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
        if claim.node_path == "step1":
            await pause(claim, self.stop)
            return
        await super().execute(client, claim)


class PausedService(PersonalService):
    worker_type = PausedWorker


class HeartbeatWorker(PersonalWorker):
    @asynccontextmanager
    async def _attempt_stop(
        self,
        client: PersonalClient,
        attempt: str,
        heartbeat: WorkerHeartbeat,
        *,
        lease_until: datetime | None = None,
    ) -> AsyncGenerator[asyncio.Event, None]:
        claim = self.channel.claim
        if claim is not None and claim.node_path == "step1":
            await pause(claim, self.stop)
        async with super()._attempt_stop(
            client, attempt, heartbeat, lease_until=lease_until
        ) as stop:
            yield stop


class HeartbeatService(PersonalService):
    worker_type = HeartbeatWorker


class RegisteredWorker(PersonalWorker):
    async def _finish(
        self,
        client: PersonalClient,
        claim: WorkerClaim,
        payload: bytes,
        closure: PersonalClosure,
        delivery: TurnDelivery,
        sink: PersonalUsageSink | None,
        stage: TurnStage | None = None,
        codex_refusal: ChatGPTFailure | None = None,
    ) -> None:
        if claim.node_path == "step1":
            assert closure.evidence is not None
            await pause(claim, self.stop)
            return
        await super()._finish(
            client, claim, payload, closure, delivery, sink, stage, codex_refusal
        )


class RegisteredService(PersonalService):
    worker_type = RegisteredWorker


class ReportingWorker(PersonalWorker):
    async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
        await super().execute(client, claim)
        sys.stdout.write(
            f"run_{claim.run_id} {claim.node_path} att_{claim.attempt_id}\n"
        )
        sys.stdout.flush()


class ReportingService(PersonalService):
    worker_type = ReportingWorker


async def generation(database: Database) -> int:
    async with database.read_transaction() as reader:
        value = await reader.scalar(select(worker.c.claim_cursor_generation))
        assert isinstance(value, int)
        return value


async def serve(root: Path, mode: str) -> None:
    clock = LeaseClock()
    stop = asyncio.Event()
    with (
        personal_state_lock(root, None) as data,
        captured(COMPONENT, LoggingSettings(), "recovery", clock.now) as capture,
        isolated_owner() as owner,
    ):
        settings, exists = prepare_directory(root, owner=data)
        await prepare_database(settings, exists, clock, owner=data)
        database = Database(settings, observe_sqlite_serving=True)
        try:
            service_type = {
                "pause": PausedService,
                "registered": RegisteredService,
                "heartbeat": HeartbeatService,
                "resume": PersonalService,
                "resolve": ReportingService,
            }[mode]
            service = service_type(
                database, root / "unused", clock, capture.diagnostics
            )
            await service.recover()
            async with (
                DeploymentPreparer(
                    clock,
                    owner,
                    parameter_binding=parameter_binding(),
                    binding=publication_binding(),
                ) as preparer,
                running_app(service.application(preparer)) as url,
                running_worker(service),
            ):
                loop = asyncio.get_running_loop()
                loop.add_signal_handler(signal.SIGUSR1, clock.expire)
                recovered = asyncio.Event()

                def shutdown() -> None:
                    stop.set()
                    recovered.set()

                loop.add_signal_handler(signal.SIGTERM, shutdown)
                loop.add_signal_handler(signal.SIGUSR2, recovered.set)
                sys.stdout.write(url + "\n")
                sys.stdout.flush()
                if mode == "resume":
                    await recovered.wait()
                    if stop.is_set():
                        return
                    before = await generation(database)
                    while not stop.is_set() and await generation(database) < before + 2:
                        await asyncio.sleep(0.05)
                    sys.stdout.write("polled\n")
                    sys.stdout.flush()
                await stop.wait()
        finally:
            await database.close_sqlite_serving()


@asynccontextmanager
async def api(
    root: Path, token: str, mode: str
) -> AsyncGenerator[tuple[KoraClient, asyncio.subprocess.Process, str], None]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.api.test_personal_lease_recovery",
        str(root),
        mode,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
        env={"HOME": str(root), "PATH": os.defpath},
    )
    try:
        assert process.stdout is not None
        url = (await process.stdout.readline()).decode().strip()
        assert url.startswith("http://127.0.0.1:")
        async with KoraClient(url, token) as client:
            yield client, process, url
    finally:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
        await process.wait()


async def start(client: KoraClient, root: Path, graph: str, marker: str) -> str:
    path = root / f"{graph}.py"
    path.write_text(
        SOURCE if graph == "persist" else SOURCE.replace("persist", "recover") + STEPS
    )
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    deploy = DeployRequest(
        graph=graph, ir=OpaqueObject(compiled.document), resources=()
    )
    version = (await client.deploy("default", deploy)).response.graph_version_id
    request = TriggerRequest(
        params=OpaqueObject({"marker": marker}), graph_version=version
    )
    accepted = (await client.trigger("default", graph, request, marker)).response
    assert isinstance(accepted, AcceptedRun)
    return accepted.run_id


async def wait_event(client: KoraClient, run_id: str, kind: str) -> None:
    while True:
        events = (await client.list_run_events("default", run_id)).response.items
        if any(item.kind == kind for item in events):
            return
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("mode", ["pause", "heartbeat", "registered", "early"])
@pytest.mark.asyncio
async def test_personal_survives_killed_dispatcher_without_repeating_step(
    storage_dir: Path,
    mode: str,
) -> None:
    settings, exists = prepare_directory(storage_dir)
    token = (await prepare_database(settings, exists, SystemClock())).cli_credential
    assert token is not None
    async with (
        asyncio.timeout(45),
        api(storage_dir, token, "pause" if mode == "early" else mode) as (
            client,
            old,
            _,
        ),
    ):
        interrupted = await start(client, storage_dir, "recover", "active")
        assert old.stdout is not None
        claimed = (await old.stdout.readline()).decode().strip()
        events = (await client.list_run_events("default", interrupted)).response.items
        assert any(
            item.kind == "attempt.claimed" and item.attempt_id == "att_" + claimed
            for item in events
        )
        old.kill()
        assert await old.wait() == -signal.SIGKILL

    async with (
        asyncio.timeout(45),
        api(storage_dir, token, "resume") as (client, new, url),
    ):
        independent = await start(client, storage_dir, "persist", "postkill")
        await wait_event(client, independent, "node.waiting")
        if mode != "early":
            new.send_signal(signal.SIGUSR1)
            await wait_event(client, interrupted, "attempt.recovery_required")
            new.send_signal(signal.SIGUSR2)
            assert new.stdout is not None
            assert await new.stdout.readline() == b"polled\n"
        preview = (
            await client.preview_run_cancellation("default", interrupted)
        ).response
        cancellation = await kora(
            ["cancel", interrupted, "--json"],
            {"KORA_URL": url, "KORA_TOKEN": token, "KORA_NAMESPACE": "default"},
        )
        receipt = CancellationReceipt.model_validate_json(cancellation.stdout)
        if mode == "early":
            new.send_signal(signal.SIGUSR1)
            await wait_event(client, interrupted, "attempt.cancelled")
            new.send_signal(signal.SIGUSR2)
        after = (await client.preview_run_cancellation("default", interrupted)).response
        await wait_event(client, independent, "run.succeeded")
        result = (await client.get_run_result("default", independent)).response
        later = await start(client, storage_dir, "persist", "after-cancel")
        await wait_event(client, later, "run.succeeded")
        saved = (await client.get_run_result("default", later)).response
        history = (await client.list_run_events("default", interrupted)).response
        new.terminate()
        code = await new.wait()
    database = Database(settings, observe_sqlite_serving=True)
    try:
        async with database.read_transaction() as reader:
            grants = (
                await reader.execute(
                    select(
                        attempt.c.lease_epoch,
                        attempt_dispatcher.c.mode,
                        attempt.c.status,
                        attempt.c.execution_state,
                        attempt.c.recovery_required,
                        attempt.c.current_dispatcher_open,
                        attempt.c.outcome.is_(None),
                    )
                    .join(
                        attempt_dispatcher,
                        attempt_dispatcher.c.attempt_id == attempt.c.id,
                    )
                    .where(attempt.c.id == claimed)
                )
            ).all()
    finally:
        await database.close_sqlite_serving()

    assert code == cancellation.code == 0
    assert receipt.status == (
        "cancellation_requested" if mode == "early" else "cancelled"
    )
    assert preview.outstanding_attempts == 1
    assert receipt.outstanding_attempts == (1 if mode == "early" else 0)
    assert after.outstanding_attempts == 0
    assert result.output == {"marker": "postkill", "epoch": 48}
    assert saved.output == {"marker": "after-cancel", "epoch": 48}
    kinds = [item.kind for item in history.items]
    assert kinds.count("attempt.execution_unknown") == 1
    assert kinds.count("attempt.recovery_required") == 1
    assert kinds.count("attempt.claimed") == 2
    assert kinds.count("node.succeeded") == 1
    assert kinds.count("attempt.cancelled") == 1
    assert "run.cancelled" in kinds
    assert grants == [(1, "execute", "cancelled", "stopped", False, False, True)]


async def interrupt_registered_step(storage_dir: Path, token: str) -> tuple[str, str]:
    async with (
        asyncio.timeout(45),
        api(storage_dir, token, "registered") as (client, old, _),
    ):
        run = await start(client, storage_dir, "recover", "active")
        assert old.stdout is not None
        attempt_id = "att_" + (await old.stdout.readline()).decode().strip()
        old.kill()
        await old.wait()
    return run, attempt_id


@pytest.mark.parametrize("failure", ["missing_node", "dependency_write"])
@pytest.mark.asyncio
async def test_failed_resolution_is_unavailable_and_rolls_back(
    storage_dir: Path, failure: str
) -> None:
    settings, exists = prepare_directory(storage_dir)
    token = (await prepare_database(settings, exists, SystemClock())).cli_credential
    assert token is not None
    run, attempt_id = await interrupt_registered_step(storage_dir, token)
    database = Database(settings, observe_sqlite_serving=True)
    try:
        async with database.transaction() as writer:
            if failure == "missing_node":
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == run[4:],
                        node_instance.c.node_path == "step2",
                    )
                    .values(node_path="unexpected")
                )
            else:
                await writer.execute(
                    text(
                        "CREATE TRIGGER refuse_dependency BEFORE UPDATE OF status "
                        "ON node_instance WHEN NEW.status = 'upstream_failed' "
                        "BEGIN SELECT RAISE(ABORT, 'dependency write refused'); END"
                    )
                )
    finally:
        await database.close_sqlite_serving()
    async with (
        asyncio.timeout(45),
        api(storage_dir, token, "resume") as (client, new, _),
    ):
        new.send_signal(signal.SIGUSR1)
        await wait_event(client, run, "attempt.recovery_required")
        preview = (await client.preview_run_cancellation("default", run)).response
        command = ResolveRunRequest(
            revision=preview.revision, decision="fail", attempt_id=attempt_id
        )

        with pytest.raises(ApiError) as error:
            await client.resolve_run("default", run, command)
        after = (await client.preview_run_cancellation("default", run)).response
        history = (await client.list_run_events("default", run)).response.items

    assert error.value.status == 503
    assert error.value.code == "API011"
    assert after == preview
    assert not any(
        item.kind in ("attempt.failed", "run.failure_authorized") for item in history
    )


@pytest.mark.parametrize("decision", ["retry", "fail"])
@pytest.mark.asyncio
async def test_operator_resolves_killed_dispatcher(
    storage_dir: Path, decision: str
) -> None:
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, SystemClock())
    token = issued.cli_credential
    assert token is not None
    run, attempt_id = await interrupt_registered_step(storage_dir, token)
    async with (
        asyncio.timeout(45) as progress,
        api(storage_dir, token, "resolve") as (client, new, url),
    ):
        following = await start(client, storage_dir, "persist", "following")
        await wait_event(client, following, "node.waiting")
        before = (await client.preview_run_cancellation("default", run)).response
        early_request = ResolveRunRequest(
            revision=before.revision,
            decision="retry" if decision == "retry" else "fail",
            attempt_id=attempt_id,
        )

        with pytest.raises(ApiError) as early:
            await client.resolve_run("default", run, early_request)
        unchanged = (await client.preview_run_cancellation("default", run)).response

        assert early.value.status == 409
        assert early.value.code == "API006"
        assert b"attempt.recovery_required" in early.value.content
        assert unchanged == before

        new.send_signal(signal.SIGUSR1)
        await wait_event(client, run, "attempt.recovery_required")
        preview = (await client.preview_run_cancellation("default", run)).response
        env = {"KORA_URL": url, "KORA_TOKEN": token, "KORA_NAMESPACE": "default"}
        args = [
            "runs",
            "resolve",
            run,
            "--" + decision,
            "--attempt",
            attempt_id,
            "--json",
        ]

        stale = await kora([*args, "--revision", before.revision], env)
        invalid = await kora([*args, "--revision", "0" * 64], env)
        result = await kora(args, env)
        receipt = ResolutionReceipt.model_validate_json(result.stdout)
        replay = await client.resolve_run(
            "default",
            run,
            ResolveRunRequest(
                revision=preview.revision,
                decision=receipt.decision,
                attempt_id=attempt_id,
            ),
        )
        async with tools(url, issued, "operating") as session:
            confirmed = await tool(
                session,
                "kora_resolve_run",
                {
                    "namespace": "default",
                    "run_id": run,
                    "decision": decision,
                    "revision": preview.revision,
                    "attempt_id": attempt_id,
                },
            )
        pending = {(following, "saved")}
        if decision == "retry":
            pending.update((run, f"step{step}") for step in STEP_NUMBERS)
        assert new.stdout is not None
        while pending:
            completed, path, attempt_id_seen = (
                (await new.stdout.readline()).decode().split()
            )
            assert (completed, path) in pending
            if path == "step1":
                assert attempt_id_seen == receipt.next_attempt_id
            pending.remove((completed, path))
            progress.reschedule(asyncio.get_running_loop().time() + 45)
        if decision == "fail":
            await wait_event(client, run, "run.failed")
        following_history = (
            await client.list_run_events("default", following)
        ).response.items
        history = (await client.list_run_events("default", run)).response.items
        saved = (
            (await client.get_run_result("default", run)).response
            if decision == "retry"
            else None
        )

    assert stale.code != 0
    assert b"API006" in stale.stdout
    assert b"revision does not match" in stale.stdout
    assert invalid.code != 0
    assert b"API006" in invalid.stdout
    assert b"revision does not match" in invalid.stdout
    assert result.code == 0
    assert receipt.attempt_id == attempt_id
    assert receipt == replay.response == ResolutionReceipt.model_validate(confirmed)
    assert receipt.decision == decision
    assert any(item.kind == "run.succeeded" for item in following_history)
    assert sum(item.kind == "attempt.failed" for item in history) == 1
    if decision == "retry":
        assert any(item.kind == "run.succeeded" for item in history)
        assert saved is not None
        assert saved.output == {"marker": "active", "epoch": 54}
        assert any(
            item.attempt_id == receipt.next_attempt_id
            and item.kind == "attempt.succeeded"
            for item in history
        )
    else:
        assert receipt.next_attempt_id is None


@asynccontextmanager
async def isolated_process() -> AsyncGenerator[asyncio.subprocess.Process, None]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        "import sys; sys.stdin.read()",
        stdin=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


@pytest.mark.asyncio
async def test_recovery_requires_dispatcher_and_runner_exit(storage_dir: Path) -> None:
    observer = PersonalRecovery(storage_dir, DOMAIN, SystemClock())
    async with isolated_process() as old, isolated_process() as runner:
        dispatch = grant(1, process=identity_of(old.pid).model_dump(mode="json"))
        binding = GrantBinding.model_validate(dispatch)
        history = GrantHistorySnapshot.model_validate(grant_snapshot([dispatch]))
        closure = PersonalClosure(
            registry=storage_dir / "claude-registry",
            grant=binding,
            history=history,
            attempt_id=ATTEMPT,
        )
        registration = ProcessRegistration(
            process=identity_of(runner.pid),
            acquisition_operation_id=new_operation_id(),
            process_group_id=runner.pid,
            session_id=runner.pid,
        )

        active = await observer.observe(history, binding, False)
        old.kill()
        await old.wait()
        missing = await observer.observe(history, binding, True)
        closure.register(registration)
        live = await observer.observe(history, binding, True)
        runner.kill()
        await runner.wait()
        stopped = await observer.observe(history, binding, True)
        next(closure.registry.glob("*.process.v1.json")).write_bytes(b"{}")
        damaged = await observer.observe(history, binding, True)

    assert active is missing is live is damaged is None
    assert stopped == EvidenceScope.LEADER_GROUP


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1]), sys.argv[2]))
