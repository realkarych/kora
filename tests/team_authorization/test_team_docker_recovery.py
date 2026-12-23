import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from kora.client import KoraClient
from kora.client.errors import NO_CORRELATION, ApiError
from kora.client.team_http_worker import TeamHttpWorkerClient
from kora.conformance.capture import Capture
from kora.db.identifiers import IdentifierGenerator
from kora.models.team_http_worker import (
    WorkerAgentCompleteRequest,
    WorkerAgentCompleteResponse,
    WorkerAgentSealRequest,
    WorkerAgentSealResponse,
)
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_history import WorkerHistoryQuery
from kora.plugins.runtime.docker import (
    BindingState,
    DockerRuntime,
    DockerRuntimeConfiguration,
)
from kora.protocols.deadline_records import (
    DeadlineEnvelope,
    DeadlineValue,
    instant_text,
)
from kora.protocols.evidence import EvidenceScope, TerminationReceipt
from kora.protocols.history import (
    GrantHistoryPage,
    GrantHistoryPosition,
    chain_step,
    record_bytes,
)
from kora.protocols.identity import MAX_PID, GrantBinding
from kora.protocols.storage_models import ContentAddress, ContentRef, StorageIdentity
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat
from kora.runner.registry import FirstClosureRecord
from kora.standalone.team_docker_worker import DockerHost, DockerWorkerExecutor
from kora.standalone.team_http_worker_loop import (
    TeamHttpWorkerLoop,
    WorkerExecutionOutcome,
    WorkerExecutionRefused,
)
from tests.api.support import api_capture
from tests.engine.test_container_evidence import make_team_worker
from tests.plugins.runtime.docker.test_runtime import IMAGE_REF
from tests.team_authorization.test_team_docker_worker import CandidateEngine

__all__ = ["api_capture"]


def candidate(
    root: Path, capture: Capture, mode: str
) -> tuple[DockerWorkerExecutor, CandidateEngine, WorkerClaim]:
    worker, claim, _ = make_team_worker("docker", EvidenceScope.CONTAINER_CGROUP_V2)
    process = worker.registration.process.model_copy(
        update={"pid_namespace": "pid-1", "pid": MAX_PID}
    )
    grant = claim.current_grant.model_copy(update={"process": process})
    history = claim.grant_history
    claim = claim.model_copy(
        update={
            "current_grant": grant,
            "process": process,
            "execution_context": claim.execution_context.model_copy(
                update={"runtime": "docker"}
            ),
            "grant_history": history.model_copy(
                update={"digest": chain_step(history.seed(), record_bytes(grant))}
            ),
        }
    )
    hierarchy = root / "cgroup"
    hierarchy.mkdir()
    (hierarchy / "cgroup.controllers").write_text("cpu pids memory\n")
    mount = root / "mountinfo"
    mount.write_text(f"20 1 0:29 / {hierarchy} rw - cgroup2 cgroup rw\n")
    host = DockerHost(process, hierarchy, mount)
    engine = CandidateEngine(host, mode)
    config = DockerRuntimeConfiguration(
        socket_path=str(root / "engine.sock"),
        state_root=str(root.resolve() / "registry"),
        cgroup_root=str(hierarchy),
        execution_domain_id=grant.execution_domain_id,
        worker_id=grant.worker_id,
        incarnation_id=grant.incarnation_id,
        lease_epoch=1,
        image=IMAGE_REF,
        user="65534:65534",
        entrypoint=("/usr/bin/candidate",),
        pids_limit=16,
        memory_bytes=64 * 1024 * 1024,
    )
    executor = DockerWorkerExecutor(
        DockerRuntime(config, engine=engine),
        worker.installation,
        host,
        capture.diagnostics,
        engine.clock,
    )
    return executor, engine, claim


class Control(KoraClient):
    def __init__(
        self,
        claim: WorkerClaim,
        engine: CandidateEngine,
        timing: str,
        grants: tuple[GrantBinding, ...] = (),
    ) -> None:
        self.claim = claim
        self.engine = engine
        self.timing = timing
        self.grants = grants
        self.queries: list[WorkerHistoryQuery] = []
        self.heartbeats: list[WorkerHeartbeat] = []
        self.closures: list[WorkerHeartbeat] = []
        self.cancelled = False

    async def grant_history(
        self, attempt_id: str, query: WorkerHistoryQuery
    ) -> GrantHistoryPage:
        self.queries.append(query)
        assert attempt_id == self.claim.attempt_id
        assert query.tip() == self.claim.grant_history.tip()
        assert query.dispatcher_id == self.claim.dispatcher_id
        assert query.lease_epoch == self.claim.lease_epoch
        start = query.start()
        if self.timing == "gap" and query.received_count == 1:
            start = self.queries[0].start()
        grant = self.grants[start.received_count]
        end = GrantHistoryPosition(
            received_count=start.received_count + 1,
            after_epoch=grant.lease_epoch,
            prefix_digest=chain_step(start.prefix_digest, record_bytes(grant)),
        )
        return GrantHistoryPage(
            snapshot=self.claim.grant_history,
            start=start,
            grants=(grant,),
            end=end,
            complete=end == query.tip(),
        )

    async def heartbeat_attempt(
        self, attempt_id: str, heartbeat: WorkerHeartbeat
    ) -> HeartbeatResponse:
        assert attempt_id == self.claim.attempt_id
        assert heartbeat.lease_epoch == self.claim.lease_epoch
        assert heartbeat.dispatcher_id == self.claim.dispatcher_id
        self.heartbeats.append(heartbeat)
        history = self.claim.grant_history
        closing = heartbeat.evidence is not None
        number = len(self.heartbeats)
        if closing:
            assert not self.engine.containers
            assert not self.engine.volumes
            self.closures.append(heartbeat)
        elif number == 3 and self.timing in ("running", "revoked", "unproven"):
            assert await asyncio.to_thread(self.engine.running.wait, 5)
            if self.timing == "revoked":
                raise ApiError(409, "API002", {}, b"", NO_CORRELATION)
            self.cancelled = True
        if (
            self.timing == "before_seal"
            and number == 1
            or self.timing == "after_seal"
            and number == 2
            or self.timing == "at_closure"
            and closing
        ):
            self.cancelled = True
        if self.timing == "wrong_history" or self.timing == "unverified" and closing:
            history = history.model_copy(update={"digest": "0" * 64})
        return HeartbeatResponse(
            desired_state="cancel" if self.cancelled else "run",
            mode="recover" if self.cancelled else self.claim.mode,
            lease_until=self.engine.clock.now() + timedelta(seconds=120),
            grant_history=None if self.closures else history,
            grant_history_verified=history if self.closures else None,
            permitted_actions=("observe", "retire")
            if self.grants or self.cancelled
            else ("report_result",)
            if closing
            else ("seal_request",)
            if number == 1
            else ("observe", "retire"),
        )


class Reports(TeamHttpWorkerClient):
    def __init__(self) -> None:
        self.seals: list[WorkerAgentSealRequest] = []
        self.results: list[WorkerAgentCompleteRequest] = []

    async def seal(
        self, attempt_id: str, request: WorkerAgentSealRequest
    ) -> WorkerAgentSealResponse:
        self.seals.append(request)
        return WorkerAgentSealResponse(
            accepted="seal",
            attempt_id=attempt_id,
            request_digest=request.request_digest,
        )

    async def complete(
        self, attempt_id: str, request: WorkerAgentCompleteRequest
    ) -> WorkerAgentCompleteResponse:
        self.results.append(request)
        return WorkerAgentCompleteResponse(
            accepted="complete",
            attempt_id=attempt_id,
            request_digest=request.request_digest,
            outcome="failed",
        )


def worker_loop(
    executor: DockerWorkerExecutor, control: Control, reports: Reports
) -> TeamHttpWorkerLoop:
    grant = control.claim.current_grant
    return TeamHttpWorkerLoop(
        worker_id=grant.worker_id,
        incarnation_id=grant.incarnation_id,
        execution_domain_id=grant.execution_domain_id,
        runtime="docker",
        version="1",
        process=executor.process,
        control=control,
        worker_http=reports,
        executor=executor,
        prepare_request=executor.prepare_request,
        clock=executor.clock,
        identifiers=IdentifierGenerator(executor.clock.now),
        poll_interval=0.01,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before_seal", "after_seal"])
async def test_before_launch_cancellation_does_not_invent_docker_evidence(
    tmp_path: Path, api_capture: Capture, timing: str
) -> None:
    executor, engine, claim = candidate(tmp_path, api_capture, "failed")
    control, reports = Control(claim, engine, timing), Reports()
    worker = worker_loop(executor, control, reports)

    result = await worker.execute_claim(claim)

    assert result is None
    assert not worker.stop.is_set()
    assert not engine.calls
    assert len(reports.seals) == int(timing == "after_seal")
    assert not control.closures
    assert not reports.results


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timing", ["running", "shutdown", "deadline", "revoked", "at_closure"]
)
async def test_interrupted_execution_joins_then_reports_only_verified_shutdown(
    tmp_path: Path, api_capture: Capture, timing: str
) -> None:
    executor, engine, claim = candidate(tmp_path, api_capture, "wait")
    if timing == "deadline":
        value = DeadlineValue(
            at=instant_text(engine.clock.now() + timedelta(seconds=6)),
            scope_kind="attempt",
            scope_id=claim.attempt_id,
            clock_uncertainty_us="1000000",
            grace_seconds=30,
        )
        claim = claim.model_copy(
            update={"deadline": DeadlineEnvelope(version=1, value=value)}
        )
    control, reports = Control(claim, engine, timing), Reports()
    worker = worker_loop(executor, control, reports)

    task = asyncio.create_task(worker.execute_claim(claim))
    started = await asyncio.to_thread(engine.running.wait, 5)
    if timing in ("shutdown", "at_closure"):
        worker.stop.set()
    if timing == "deadline":
        engine.clock.elapsed = 5
    result = await asyncio.wait_for(task, 5)

    assert started
    assert worker.stop.is_set() == (timing in ("shutdown", "at_closure"))
    assert len(engine.stop_timeouts) == 1
    assert len(reports.seals) == 1
    (closed,) = control.closures
    assert closed.grant_history_complete == claim.grant_history
    evidence = closed.evidence
    assert evidence is not None
    assert isinstance(evidence.runtime, TerminationReceipt)
    assert evidence.runtime.scope == EvidenceScope.CONTAINER_CGROUP_V2
    assert evidence.runtime.container is not None
    assert (
        evidence.runtime.container.labels.request_digest
        == "sha256:" + reports.seals[0].request_digest
    )
    (dispatcher,) = evidence.dispatchers
    assert dispatcher.dispatcher_key() == (claim.dispatcher_id, 1)
    assert dispatcher.provenance == "registry_acknowledgement"
    (ack,) = executor.runtime.registry.root.rglob("*.first-closure.v1.json")
    assert (
        FirstClosureRecord.model_validate_json(ack.read_bytes()).closure == dispatcher
    )
    if timing in ("running", "at_closure"):
        assert not reports.results
        assert result is None
    else:
        (reported,) = reports.results
        assert reported.result is None
        assert reported.error_class == (
            "timeout" if timing == "deadline" else "infrastructure"
        )
        assert result is not None
        assert result.outcome == "failed"


@pytest.mark.asyncio
async def test_failed_stop_keeps_docker_work_charged(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, engine, claim = candidate(tmp_path, api_capture, "wait")
    engine.stop_fault = "persistent"
    control, reports = Control(claim, engine, "unproven"), Reports()
    worker = worker_loop(executor, control, reports)

    with pytest.raises(WorkerExecutionRefused):
        await asyncio.wait_for(worker.execute_claim(claim), 5)

    assert engine.containers
    assert engine.volumes
    assert len(engine.stop_timeouts) == 2
    assert not control.closures
    assert not reports.results
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


def recovery_claim(
    claim: WorkerClaim, restarted: DockerWorkerExecutor, digest: str
) -> WorkerClaim:
    current = claim.current_grant.model_copy(
        update={
            "incarnation_id": restarted.runtime.config.incarnation_id,
            "lease_epoch": 2,
            "process": restarted.process,
            "dispatcher_id": "disp-2",
        }
    )
    snapshot = claim.grant_history
    history = snapshot.model_copy(
        update={
            "count": 2,
            "upper_epoch": 2,
            "digest": chain_step(snapshot.digest, record_bytes(current)),
        }
    )
    request = ClaimRequestDescriptor(
        version=1,
        digest=digest,
        storage_ref=ContentRef(
            version=1,
            address=ContentAddress(
                version=1,
                storage_identity=StorageIdentity(version=1, store_id="local"),
                payload_digest=digest,
            ),
            object_incarnation="saved",
            total_size=100,
        ),
        payload_state="present",
        retention_class="combined",
    )
    return claim.model_copy(
        update={
            "mode": "recover",
            "lease_epoch": current.lease_epoch,
            "dispatcher_id": current.dispatcher_id,
            "process": current.process,
            "current_grant": current,
            "grant_history": history,
            "permitted_actions": ("observe", "retire"),
            "execution_request": request,
        }
    )


async def restart(
    root: Path, capture: Capture, scenario: str
) -> tuple[DockerWorkerExecutor, Control, Reports]:
    executor, engine, original = candidate(
        root, capture, "failed" if scenario == "acknowledged" else "wait"
    )
    payload = executor.prepare_request(original)
    deadline = asyncio.get_running_loop().time() + 10
    stop = asyncio.Event()
    if scenario in ("ambiguous_create", "lost_start"):
        engine.fail_create_after_commit = True
        with pytest.raises(WorkerExecutionRefused):
            await executor.execute(original, payload, deadline=deadline, stop=stop)
        if scenario == "lost_start":
            registry = executor.runtime.registry
            (reserved,) = registry.find_by_attempt(
                attempt_id=original.attempt_id,
                execution_domain_id=original.execution_domain_id,
            )
            (container_id,) = engine.containers
            registry.record_created(reserved.key, container_id=container_id)
            engine.start_container(container_id)
    elif scenario == "acknowledged":
        await executor.execute(original, payload, deadline=deadline, stop=stop)
    else:
        if scenario == "terminated":
            engine.keep_volume_on_delete = True
        else:
            engine.stop_fault = "persistent"
        task = asyncio.create_task(
            executor.execute(original, payload, deadline=deadline, stop=stop)
        )
        assert await asyncio.to_thread(engine.running.wait, 5)
        stop.set()
        with pytest.raises(WorkerExecutionRefused):
            await task
        engine.stop_fault = ""
        engine.keep_volume_on_delete = False
        engine.stop_timeouts.clear()
    process = executor.process.model_copy(update={"pid": MAX_PID - 1})
    if scenario == "same_process":
        process = executor.process
    if scenario == "different_namespace":
        process = process.model_copy(update={"pid_namespace": "pid-2"})
    config = executor.runtime.config.model_copy(update={"incarnation_id": "inc-2"})
    restarted = replace(
        executor,
        runtime=DockerRuntime(config, engine=engine),
        host=replace(executor.host, process=process),
    )
    digest = "sha256:" + (
        "0" * 64 if scenario == "digest" else sha256(payload).hexdigest()
    )
    claim = recovery_claim(original, restarted, digest)
    grants = (original.current_grant, claim.current_grant)
    return restarted, Control(claim, engine, scenario, grants), Reports()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["running", "lost_start", "terminated", "acknowledged"]
)
async def test_fresh_supervisor_retires_original_and_replays_exact_evidence(
    tmp_path: Path, api_capture: Capture, scenario: str
) -> None:
    executor, control, reports = await restart(tmp_path, api_capture, scenario)
    worker = worker_loop(executor, control, reports)
    engine, claim = control.engine, control.claim
    registry = executor.runtime.registry
    (before,) = registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )
    engine.stop_timeouts.clear()

    def advance_clock(container_id: str, volume_id: str) -> None:
        engine.clock.elapsed += 5

    engine.on_remove = advance_clock

    result = await worker.execute_claim(claim)
    finished = engine.clock.now()
    engine.clock.elapsed += 1
    replay = await worker.execute_claim(claim)

    assert result is None
    assert replay is None
    assert not reports.seals
    assert not reports.results
    assert [q.received_count for q in control.queries] == [0, 1, 0, 1]
    assert len(engine.create_payloads) == 1
    assert engine.calls.count(("start_container", str(before.container_id))) == 1
    assert engine.stop_timeouts == (
        [0] if scenario in ("running", "lost_start") else []
    )
    assert not engine.containers
    assert not engine.volumes
    after = registry.get(before.key)
    assert after is not None
    assert after.state == BindingState.CLEANED
    first, second = control.closures
    assert record_bytes(first) == record_bytes(second)
    assert first.grant_history_complete == claim.grant_history
    closure = first.evidence
    assert closure is not None
    assert isinstance(closure.runtime, TerminationReceipt)
    container = closure.runtime.container
    assert container is not None
    assert container.cgroup_absent
    assert container.container_id == before.container_id
    assert container.labels.request_digest == before.key.request_digest
    assert container.labels.nonce == before.nonce
    previous, current = closure.dispatchers
    assert previous.dispatcher_key() == (before.key.dispatcher_id, 1)
    assert previous.quiescence.worker_incarnation_id == before.key.incarnation_id
    if scenario == "acknowledged":
        assert previous.provenance == "registry_acknowledgement"
    else:
        assert previous.provenance == "runtime_observed_process_exit"
        assert previous.process == control.grants[0].process
    assert current.dispatcher_key() == (claim.dispatcher_id, claim.lease_epoch)
    assert current.provenance == "registry_acknowledgement"
    assert current.quiescence.closed_at == finished


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "gap",
        "wrong_history",
        "digest",
        "first_grant",
        "same_process",
        "different_namespace",
        "restart",
        "lingering",
        "volume",
        "unverified",
    ],
)
async def test_recovery_fails_closed_on_conflicting_authority_or_runtime(
    tmp_path: Path, api_capture: Capture, scenario: str
) -> None:
    executor, control, reports = await restart(tmp_path, api_capture, scenario)
    worker = worker_loop(executor, control, reports)
    engine = control.engine
    (container,) = engine.containers.values()
    if scenario == "restart":
        container["RestartCount"] = 1
    if scenario == "lingering":
        engine.mode = "lingering"
    if scenario == "volume":
        (volume,) = engine.volumes.values()
        volume["Labels"] = {}
    if scenario == "first_grant":
        (grant,) = executor.runtime.registry.root.rglob("*.first-grant.v1.json")
        grant.write_bytes(b"{}")

    with pytest.raises(WorkerExecutionRefused):
        await worker.execute_claim(control.claim)

    assert not reports.seals
    assert not reports.results
    assert len(engine.create_payloads) == 1
    if scenario == "unverified":
        assert len(control.closures) == 1
    else:
        assert not control.closures
        assert engine.containers
        assert engine.volumes
        assert not list(executor.runtime.registry.root.rglob("*closure.v1.json"))
        if scenario not in ("lingering", "volume"):
            assert not engine.stop_timeouts


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["running", "revoked"])
async def test_prompt_rechecks_authority_after_start_and_observes_local_stop(
    tmp_path: Path, api_capture: Capture, timing: str
) -> None:
    executor, engine, claim = candidate(tmp_path, api_capture, "wait")
    control, reports = Control(claim, engine, timing), Reports()
    denied: list[bool] = []

    class PromptExecutor(DockerWorkerExecutor):
        async def execute_authorized(
            self,
            claim: WorkerClaim,
            request_payload: bytes,
            *,
            deadline: float,
            stop: asyncio.Event,
            authorize: Callable[[], Awaitable[None]],
        ) -> WorkerExecutionOutcome:
            task = asyncio.create_task(
                executor.execute(claim, request_payload, deadline=deadline, stop=stop)
            )
            try:
                assert await asyncio.to_thread(engine.running.wait, 5)
                with pytest.raises(WorkerExecutionRefused):
                    await authorize()
                denied.append(stop.is_set())
            finally:
                stop.set()
                outcome = await task
            return outcome

    prompt = PromptExecutor(
        executor.runtime,
        executor.installation,
        executor.host,
        executor.diagnostics,
        executor.clock,
    )
    worker = worker_loop(prompt, control, reports)
    worker.poll_interval = 1

    await asyncio.wait_for(worker.execute_claim(claim), 5)

    assert denied == [True]
    assert not worker.stop.is_set()
    assert len(control.closures) == 1
    assert [request.error_class for request in reports.results] == (
        ["infrastructure"] if timing == "revoked" else []
    )


@pytest.mark.asyncio
async def test_cancelling_the_loop_joins_the_supervisor_without_late_reporting(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, engine, claim = candidate(tmp_path, api_capture, "wait")
    control, reports = Control(claim, engine, "task_cancel"), Reports()
    worker = worker_loop(executor, control, reports)

    task = asyncio.create_task(worker.execute_claim(claim))
    started = await asyncio.to_thread(engine.running.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert started
    assert worker.stop.is_set()
    assert not engine.containers
    assert not engine.volumes
    assert engine.stop_timeouts == [0]
    assert not control.closures
    assert not reports.results


@pytest.mark.asyncio
async def test_recovered_ambiguous_create_is_discarded_without_start_or_receipt(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, control, reports = await restart(
        tmp_path, api_capture, "ambiguous_create"
    )
    worker = worker_loop(executor, control, reports)
    engine = control.engine

    result = await worker.execute_claim(control.claim)

    assert result is None
    assert not reports.seals
    assert not reports.results
    assert not control.closures
    assert len(engine.create_payloads) == 1
    assert not any(operation == "start_container" for operation, _ in engine.calls)
    assert not engine.containers
    assert not engine.volumes
    assert not list(executor.runtime.registry.root.rglob("*closure.v1.json"))


@pytest.mark.asyncio
async def test_replay_refuses_inconsistent_retained_dispatcher_evidence(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, control, reports = await restart(tmp_path, api_capture, "running")
    worker = worker_loop(executor, control, reports)
    await worker.execute_claim(control.claim)
    (ack,) = executor.runtime.registry.root.rglob("*.first-closure.v1.json")
    saved = FirstClosureRecord.model_validate_json(ack.read_bytes())
    quiescence = saved.closure.quiescence.model_copy(
        update={"dispatcher_id": "foreign"}
    )
    altered = saved.closure.model_copy(update={"quiescence": quiescence})
    ack.write_bytes(record_bytes(saved.model_copy(update={"closure": altered})))

    with pytest.raises(WorkerExecutionRefused):
        await worker.execute_claim(control.claim)

    assert len(control.closures) == 1
    assert not reports.results
    assert len(control.engine.create_payloads) == 1
