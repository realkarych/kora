import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal, cast

import pytest
from sqlalchemy import update

from kora.api.agent_execution import AgentExecutionRefused
from kora.cel_eval.thread import Evaluator
from kora.client import KoraClient
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.reads import has_physical_attempt
from kora.db.tables import api_token, attempt, node_instance, worker
from kora.engine.agent_completion import AgentCompletionRefused, finish_agent
from kora.engine.attempt_heartbeats import heartbeat_attempt
from kora.engine.heartbeat_context import heartbeat_context
from kora.engine.heartbeat_evidence import (
    HeartbeatEvidenceRejected,
    HeartbeatGrant,
    WorkerRecovery,
    accept_heartbeat_evidence,
)
from kora.engine.team_execution import TeamExecution
from kora.ir import ErrorClass
from kora.ir.cost import PriceRevision, UsageCoverage
from kora.models.first_agent import (
    FirstAgentInstallation,
    FirstAgentProvider,
)
from kora.models.graphs import OpaqueObject
from kora.models.worker_claims import ClaimExecutionContext, WorkerClaim
from kora.models.workers import WorkerRegistration
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.protocols.deadline_records import DeadlineEnvelope
from kora.protocols.deadlines import ClockSample
from kora.protocols.evidence import (
    ClosureEvidence,
    ContainerLabels,
    ContainerTerminationEvidence,
    DispatcherClosure,
    DispatcherQuiescence,
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.harness import (
    DenialSample,
    OutputCandidate,
    SessionResult,
    UnconfirmedSample,
)
from kora.protocols.history import (
    GRANT_HISTORY_LABEL,
    GrantHistorySnapshot,
    chain_seed,
    chain_step,
    record_bytes,
)
from kora.protocols.identity import GrantBinding, ProcessIdentity
from kora.protocols.worker_heartbeats import HeartbeatResponse
from kora.standalone.personal_exchange import PersonalChannel, PersonalClient
from kora.standalone.team_worker import TeamTurn, TeamWorker
from tests.api.claim_support import admit_expiry_run
from tests.api.deployment_cases import evaluator
from tests.engine.claim_support import WORKER_BYTES, claim_case, state
from tests.engine.heartbeat_support import (
    HEARTBEAT_LIMITS,
    heartbeat_body,
    self_closure,
)
from tests.engine.test_agent_completion import REQUEST, SOURCE, publish
from tests.engine.test_attempt_heartbeats import sealed_request
from tests.team_authorization.test_team_worker import ANSWER, PARAMS

__all__ = ["evaluator"]

AT = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
CONTAINER_ID = "c" * 64
IMAGE_DIGEST = "sha256:" + "d" * 64
NONCE = "nonce-1"


def make_container(
    attempt_id: str,
    domain: str,
    *,
    request_digest: str = REQUEST,
    oom_killed: bool = False,
) -> ContainerTerminationEvidence:
    return ContainerTerminationEvidence(
        container_id=CONTAINER_ID,
        labels=ContainerLabels(
            domain=domain,
            attempt=attempt_id,
            request_digest=request_digest,
            nonce=NONCE,
        ),
        image_digest=IMAGE_DIGEST,
        restart_count=0,
        started_at=AT,
        confirmed_started_at=AT,
        status="exited",
        pid=0,
        cgroup_absent=True,
        oom_killed=oom_killed,
    )


def make_grant(
    attempt_id: str = "attempt-1", domain: str = "domain-1"
) -> HeartbeatGrant:
    return HeartbeatGrant(
        id="dispatcher-1",
        attempt_id=attempt_id,
        execution_domain_id=domain,
        worker_id="worker-1",
        incarnation_id="incarnation-1",
        lease_epoch=1,
        mode="execute",
        process=None,
        closed_at=None,
        evidence=None,
        prefix_count=0,
        prefix_digest="0" * 64,
    )


def make_closure(grant: HeartbeatGrant) -> DispatcherClosure:
    return DispatcherClosure(
        quiescence=DispatcherQuiescence(
            attempt_id=grant.attempt_id,
            execution_domain_id=grant.execution_domain_id,
            dispatcher_id=grant.id,
            worker_incarnation_id=grant.incarnation_id,
            lease_generation=grant.lease_epoch,
            closed_at=AT,
            evidence_ref="registry:closed",
        ),
        provenance="registry_acknowledgement",
        process=None,
    )


def make_runtime(
    grant: HeartbeatGrant,
    scope: EvidenceScope,
    *,
    termination: bool = False,
    request_digest: str = REQUEST,
    oom_killed: bool = False,
) -> NormalCompletionQuiescence | TerminationReceipt:
    container = (
        make_container(
            grant.attempt_id,
            grant.execution_domain_id,
            request_digest=request_digest,
            oom_killed=oom_killed,
        )
        if scope == EvidenceScope.CONTAINER_CGROUP_V2
        else None
    )
    if termination:
        return TerminationReceipt(
            kind="termination",
            attempt_id=grant.attempt_id,
            execution_domain_id=grant.execution_domain_id,
            retirement_id="retired-1",
            stopped_at=AT,
            evidence_ref="docker:inspect",
            scope=scope,
            container=container,
        )
    return NormalCompletionQuiescence(
        kind="normal_completion",
        attempt_id=grant.attempt_id,
        execution_domain_id=grant.execution_domain_id,
        record_ref="docker:inspect",
        observed_at=AT,
        scope=scope,
        container=container,
    )


@pytest.mark.parametrize(
    ("termination", "oom_killed"),
    [
        (False, False),
        (True, False),
        (True, True),
    ],
)
def test_accept_heartbeat_evidence_accepts_docker_container_scope(
    termination: bool, oom_killed: bool
) -> None:
    grant = make_grant()
    runtime_item = make_runtime(
        grant,
        EvidenceScope.CONTAINER_CGROUP_V2,
        termination=termination,
        oom_killed=oom_killed,
    )
    evidence = ClosureEvidence(
        runtime=runtime_item,
        dispatchers=(make_closure(grant),),
        publication=None,
    )

    after, closures, changed = accept_heartbeat_evidence(
        WorkerRecovery(),
        grant,
        evidence,
        (grant,),
        1,
        runtime="docker",
    )
    stored = after.termination if termination else after.normal_completion

    assert changed == 1
    assert len(closures) == 1
    assert stored == runtime_item
    assert stored is not None
    assert stored.container is not None
    assert stored.container.oom_killed is oom_killed


def test_accept_heartbeat_evidence_replays_container_and_rejects_oom_flip() -> None:
    grant = make_grant()
    original = make_runtime(
        grant,
        EvidenceScope.CONTAINER_CGROUP_V2,
        termination=True,
        oom_killed=True,
    )
    evidence = ClosureEvidence(
        runtime=original, dispatchers=(make_closure(grant),), publication=None
    )
    after, _, changed = accept_heartbeat_evidence(
        WorkerRecovery(), grant, evidence, (grant,), 1, runtime="docker"
    )
    flipped = make_runtime(
        grant,
        EvidenceScope.CONTAINER_CGROUP_V2,
        termination=True,
        oom_killed=False,
    )

    replayed, _, replay_changed = accept_heartbeat_evidence(
        after, grant, evidence, (grant,), 1, runtime="docker"
    )

    assert changed == 1
    assert replay_changed == 0
    assert replayed == after
    with pytest.raises(HeartbeatEvidenceRejected) as refusal:
        accept_heartbeat_evidence(
            after,
            grant,
            ClosureEvidence(runtime=flipped, dispatchers=(), publication=None),
            (),
            1,
            runtime="docker",
        )
    assert refusal.value.details.item == "runtime"
    assert refusal.value.details.reason == "evidence_conflict"


@pytest.mark.parametrize(
    "scope",
    [
        EvidenceScope.LEADER_GROUP,
        EvidenceScope.LEADER_GROUP_ENV_SWEEP,
        EvidenceScope.SUBREAPER_LEADER_GROUP_ENV_SWEEP,
        EvidenceScope.ENV_SWEEP,
        EvidenceScope.NO_RUNNER_STARTED,
        EvidenceScope.FAKE_RUNTIME,
    ],
)
@pytest.mark.parametrize("personal_codex", [False, True])
def test_accept_heartbeat_evidence_refuses_host_scopes_for_docker(
    scope: EvidenceScope, personal_codex: bool
) -> None:
    grant = make_grant()
    evidence = ClosureEvidence(
        runtime=make_runtime(
            grant, scope, termination=scope == EvidenceScope.NO_RUNNER_STARTED
        ),
        dispatchers=(make_closure(grant),),
        publication=None,
    )

    with pytest.raises(HeartbeatEvidenceRejected) as refusal:
        accept_heartbeat_evidence(
            WorkerRecovery(),
            grant,
            evidence,
            (grant,),
            1,
            personal_codex=personal_codex,
            runtime="docker",
        )

    assert refusal.value.details.item == "runtime"
    assert refusal.value.details.reason == "evidence_unbound"


@pytest.mark.parametrize("runtime", [None, "local", "other"])
def test_accept_heartbeat_evidence_refuses_container_scope_for_non_docker(
    runtime: str | None,
) -> None:
    grant = make_grant()
    evidence = ClosureEvidence(
        runtime=make_runtime(grant, EvidenceScope.CONTAINER_CGROUP_V2),
        dispatchers=(make_closure(grant),),
        publication=None,
    )

    with pytest.raises(HeartbeatEvidenceRejected) as refusal:
        accept_heartbeat_evidence(
            WorkerRecovery(),
            grant,
            evidence,
            (grant,),
            1,
            personal_codex=runtime == "local",
            runtime=runtime,
        )

    assert refusal.value.details.item == "runtime"
    assert refusal.value.details.reason == "evidence_unbound"


def test_accept_heartbeat_evidence_refuses_personal_codex_for_docker() -> None:
    grant = make_grant()
    evidence = ClosureEvidence(
        runtime=make_runtime(grant, EvidenceScope.CONTAINER_CGROUP_V2),
        dispatchers=(make_closure(grant),),
        publication=None,
    )

    with pytest.raises(HeartbeatEvidenceRejected) as refusal:
        accept_heartbeat_evidence(
            WorkerRecovery(),
            grant,
            evidence,
            (grant,),
            1,
            personal_codex=True,
            runtime="docker",
        )

    assert refusal.value.details.item == "runtime"
    assert refusal.value.details.reason == "evidence_unbound"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "oom_killed"),
    [
        (None, False),
        (ErrorClass.HARNESS_ERROR, True),
    ],
)
async def test_agent_completion_accepts_docker_container_evidence(
    database: Database,
    evaluator: Evaluator,
    error: ErrorClass | None,
    oom_killed: bool,
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    decision = await case.claim(database)
    assert decision.delivery is not None
    grant = decision.delivery.system
    now = case.clock.now()
    docker_principal = case.principal.model_copy(update={"runtime": "docker"})
    async with database.transaction() as connection:
        await connection.execute(
            update(node_instance)
            .where(node_instance.c.id == case.binding.node_id)
            .values(attempt_count=1)
        )
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == case.principal.token_id)
            .values(runtime="docker")
        )
        await connection.execute(
            update(worker)
            .where(worker.c.id == case.principal.owner)
            .values(runtime="docker")
        )
        await connection.execute(
            update(attempt)
            .where(attempt.c.id == grant.attempt_id)
            .values(runtime="docker", execution_request=sealed_request())
        )
        authority = replace(
            await case.context(connection), attempt_bytes=HEARTBEAT_LIMITS.attempt_row
        )
        await authority.locks.acquire_scopes(authority.capacity_scopes("docker"))
        container = make_container(
            grant.attempt_id,
            grant.execution_domain_id,
            request_digest=REQUEST,
            oom_killed=oom_killed,
        )
        runtime_item: NormalCompletionQuiescence | TerminationReceipt = (
            TerminationReceipt(
                kind="termination",
                attempt_id=grant.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                retirement_id="retired",
                stopped_at=now,
                evidence_ref="docker:inspect",
                scope=EvidenceScope.CONTAINER_CGROUP_V2,
                container=container,
            )
            if error is not None
            else NormalCompletionQuiescence(
                kind="normal_completion",
                attempt_id=grant.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                record_ref="docker:inspect",
                observed_at=now,
                scope=EvidenceScope.CONTAINER_CGROUP_V2,
                container=container,
            )
        )
        closure = self_closure(grant).model_copy(
            update={
                "quiescence": self_closure(grant).quiescence.model_copy(
                    update={"closed_at": now}
                )
            }
        )
        body = heartbeat_body(grant).model_copy(
            update={
                "evidence": ClosureEvidence(
                    runtime=runtime_item,
                    dispatchers=(closure,),
                    publication=None,
                ),
                "grant_history_complete": grant.grant_history,
            }
        )
        await heartbeat_attempt(
            authority,
            grant.attempt_id,
            body,
            docker_principal,
            HEARTBEAT_LIMITS,
            WORKER_BYTES,
            personal_codex=False,
        )
        current = await heartbeat_context(
            connection,
            grant.attempt_id,
            body,
            docker_principal,
            case.clock.now,
            HEARTBEAT_LIMITS,
            WORKER_BYTES,
            run_id=authority.run_id,
        )
        if error is None:
            await publish(authority, current)

        await finish_agent(
            authority,
            current,
            request_digest=REQUEST,
            source_binding_digest=SOURCE if error is None else None,
            error=error,
            personal_codex=False,
        )
    rows = await state(database)
    async with database.read_transaction() as reader:
        physical = await has_physical_attempt(reader, authority.run_id)
    saved = rows["attempt"][0]
    expected = "succeeded" if error is None else "failed"
    retired = next(item for item in rows["event"] if item["kind"] == "attempt.retired")

    retired_payload = retired["payload"]
    assert isinstance(retired_payload, dict)
    retired_payload_map = cast(dict[str, object], retired_payload)
    retired_evidence = retired_payload_map["evidence"]
    assert isinstance(retired_evidence, dict)
    retired_evidence_map = cast(dict[str, object], retired_evidence)
    retired_container = retired_evidence_map["container"]
    assert isinstance(retired_container, dict)
    retired_container_map = cast(dict[str, object], retired_container)

    assert not physical
    assert saved["status"] == expected
    assert saved["error_class"] == error
    assert retired_evidence_map["scope"] == "container+cgroup_v2"
    assert retired_container_map["oom_killed"] is oom_killed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_name", "scope", "personal_codex"),
    [
        ("docker", EvidenceScope.LEADER_GROUP, False),
        ("docker", EvidenceScope.LEADER_GROUP_ENV_SWEEP, False),
        ("docker", EvidenceScope.CONTAINER_CGROUP_V2, True),
        ("local", EvidenceScope.CONTAINER_CGROUP_V2, False),
    ],
)
async def test_heartbeat_attempt_refuses_mismatched_docker_runtime_and_scope(
    database: Database,
    evaluator: Evaluator,
    runtime_name: str,
    scope: EvidenceScope,
    personal_codex: bool,
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    decision = await case.claim(database)
    assert decision.delivery is not None
    grant = decision.delivery.system
    now = case.clock.now()
    principal = case.principal.model_copy(update={"runtime": runtime_name})
    container = (
        make_container(grant.attempt_id, grant.execution_domain_id)
        if scope == EvidenceScope.CONTAINER_CGROUP_V2
        else None
    )
    runtime_item = NormalCompletionQuiescence(
        kind="normal_completion",
        attempt_id=grant.attempt_id,
        execution_domain_id=grant.execution_domain_id,
        record_ref="docker:inspect",
        observed_at=now,
        scope=scope,
        container=container,
    )
    closure = self_closure(grant).model_copy(
        update={
            "quiescence": self_closure(grant).quiescence.model_copy(
                update={"closed_at": now}
            )
        }
    )
    body = heartbeat_body(grant).model_copy(
        update={
            "evidence": ClosureEvidence(
                runtime=runtime_item,
                dispatchers=(closure,),
                publication=None,
            ),
            "grant_history_complete": grant.grant_history,
        }
    )
    async with database.transaction() as connection:
        await connection.execute(
            update(node_instance)
            .where(node_instance.c.id == case.binding.node_id)
            .values(attempt_count=1)
        )
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == case.principal.token_id)
            .values(runtime=runtime_name)
        )
        await connection.execute(
            update(worker)
            .where(worker.c.id == case.principal.owner)
            .values(runtime=runtime_name)
        )
        await connection.execute(
            update(attempt)
            .where(attempt.c.id == grant.attempt_id)
            .values(runtime=runtime_name, execution_request=sealed_request())
        )
        authority = replace(
            await case.context(connection), attempt_bytes=HEARTBEAT_LIMITS.attempt_row
        )
        await authority.locks.acquire_scopes(authority.capacity_scopes(runtime_name))

        with pytest.raises(HeartbeatEvidenceRejected) as refusal:
            await heartbeat_attempt(
                authority,
                grant.attempt_id,
                body,
                principal,
                HEARTBEAT_LIMITS,
                WORKER_BYTES,
                personal_codex=personal_codex,
            )

    rows = await state(database)
    assert refusal.value.details.item == "runtime"
    assert refusal.value.details.reason == "evidence_unbound"
    assert rows["attempt"][0]["execution_state"] == "unknown"
    assert rows["attempt_dispatcher"][0]["closed_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("digest", "personal_codex"),
    [
        ("sha256:" + "0" * 64, False),
        (REQUEST, True),
    ],
)
async def test_finish_agent_refuses_mismatched_docker_digest_or_personal_codex(
    database: Database,
    evaluator: Evaluator,
    digest: str,
    personal_codex: bool,
) -> None:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1h")
    decision = await case.claim(database)
    assert decision.delivery is not None
    grant = decision.delivery.system
    now = case.clock.now()
    principal = case.principal.model_copy(update={"runtime": "docker"})
    runtime_item = NormalCompletionQuiescence(
        kind="normal_completion",
        attempt_id=grant.attempt_id,
        execution_domain_id=grant.execution_domain_id,
        record_ref="docker:inspect",
        observed_at=now,
        scope=EvidenceScope.CONTAINER_CGROUP_V2,
        container=make_container(
            grant.attempt_id,
            grant.execution_domain_id,
            request_digest=digest,
        ),
    )
    closure = self_closure(grant).model_copy(
        update={
            "quiescence": self_closure(grant).quiescence.model_copy(
                update={"closed_at": now}
            )
        }
    )
    body = heartbeat_body(grant).model_copy(
        update={
            "evidence": ClosureEvidence(
                runtime=runtime_item,
                dispatchers=(closure,),
                publication=None,
            ),
            "grant_history_complete": grant.grant_history,
        }
    )
    async with database.transaction() as connection:
        await connection.execute(
            update(node_instance)
            .where(node_instance.c.id == case.binding.node_id)
            .values(attempt_count=1)
        )
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == case.principal.token_id)
            .values(runtime="docker")
        )
        await connection.execute(
            update(worker)
            .where(worker.c.id == case.principal.owner)
            .values(runtime="docker")
        )
        await connection.execute(
            update(attempt)
            .where(attempt.c.id == grant.attempt_id)
            .values(runtime="docker", execution_request=sealed_request())
        )
        authority = replace(
            await case.context(connection), attempt_bytes=HEARTBEAT_LIMITS.attempt_row
        )
        await authority.locks.acquire_scopes(authority.capacity_scopes("docker"))
        await heartbeat_attempt(
            authority,
            grant.attempt_id,
            body,
            principal,
            HEARTBEAT_LIMITS,
            WORKER_BYTES,
            personal_codex=False,
        )
        current = await heartbeat_context(
            connection,
            grant.attempt_id,
            body,
            principal,
            case.clock.now,
            HEARTBEAT_LIMITS,
            WORKER_BYTES,
            run_id=authority.run_id,
        )
        await publish(authority, current)

        with pytest.raises(AgentCompletionRefused):
            await finish_agent(
                authority,
                current,
                request_digest=REQUEST,
                source_binding_digest=SOURCE,
                error=None,
                personal_codex=personal_codex,
            )

    rows = await state(database)
    assert rows["attempt"][0]["status"] == "claimed"
    assert rows["attempt"][0]["outcome"] is None


@dataclass
class FakeClock:
    current: datetime = AT

    def now(self) -> datetime:
        return self.current

    def monotonic_ns(self) -> int:
        return 1_000_000

    def sample(self) -> ClockSample:
        return ClockSample(wall=self.current, monotonic_ns=1_000_000)

    async def sleep_until(self, deadline_ns: int) -> None:
        return None


class FakePersonalClient:
    def __init__(self, history: GrantHistorySnapshot) -> None:
        self.history = history
        self.heartbeats: list[object] = []

    async def heartbeat_attempt(
        self, attempt_id: str, body: object
    ) -> HeartbeatResponse:
        self.heartbeats.append(body)
        if len(self.heartbeats) == 1:
            return HeartbeatResponse(
                desired_state="run",
                lease_until=AT + timedelta(seconds=120),
                mode="execute",
                permitted_actions=("seal_request",),
                grant_history=self.history,
                grant_history_verified=None,
            )
        return HeartbeatResponse(
            desired_state="run",
            lease_until=AT + timedelta(seconds=120),
            mode="execute",
            permitted_actions=("report_result",),
            grant_history=None,
            grant_history_verified=self.history,
        )

    async def transition(self, attempt_id: str, step: str, payload: bytes) -> None:
        return None

    async def report_usage(self, attempt_id: str, report: object) -> None:
        return None


class FakeSupervisor:
    def __init__(
        self,
        scope: EvidenceScope,
        *,
        harness: str,
        version: str,
        request_digest: str | None = None,
    ) -> None:
        self.scope = scope
        self.harness = harness
        self.version = version
        self.request_digest = request_digest

    def confirmed(
        self, installation: FirstAgentInstallation, registration: WorkerRegistration
    ) -> bool:
        return True

    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn:
        digest = "sha256:" + sha256(payload).hexdigest()
        container_digest = self.request_digest or digest
        await authorize()
        container = (
            make_container(
                history.attempt_id,
                grant.execution_domain_id,
                request_digest=container_digest,
            )
            if self.scope == EvidenceScope.CONTAINER_CGROUP_V2
            else None
        )
        return TeamTurn(
            request_digest=digest,
            model="fixture",
            session=SessionResult(
                harness=self.harness,
                installed_version=self.version,
                session_id=None,
                billing_class="api_key",
                stop_reason="completed",
                terminal_reason="completed",
                api_error_status=None,
                error_class=None,
                error_summary=None,
                output=OutputCandidate(source="structured_output", value=ANSWER),
                output_diagnostic=None,
                usage=(),
                usage_coverage=UsageCoverage(
                    version=1,
                    observation_id="obs-1",
                    observation_sequence=1,
                    completeness="complete",
                    observed_at=AT,
                    attribution_gap=False,
                    observation_gap=False,
                ),
                turns=1,
                denials=DenialSample(items=(), total=0),
                denials_complete=True,
                unconfirmed_calls=UnconfirmedSample(items=(), total=0),
                policy_bypass=False,
            ),
            closure=ClosureEvidence(
                runtime=NormalCompletionQuiescence(
                    kind="normal_completion",
                    attempt_id=history.attempt_id,
                    execution_domain_id=grant.execution_domain_id,
                    record_ref="docker:inspect",
                    observed_at=AT,
                    scope=self.scope,
                    container=container,
                ),
                dispatchers=(
                    DispatcherClosure(
                        quiescence=DispatcherQuiescence(
                            attempt_id=history.attempt_id,
                            execution_domain_id=grant.execution_domain_id,
                            dispatcher_id=grant.dispatcher_id,
                            worker_incarnation_id=grant.incarnation_id,
                            lease_generation=grant.lease_epoch,
                            closed_at=AT,
                            evidence_ref="docker:inspect",
                        ),
                        provenance="registry_acknowledgement",
                        process=None,
                    ),
                ),
                publication=None,
            ),
        )


def make_team_worker(
    runtime_name: str,
    scope: EvidenceScope,
    *,
    request_digest: str | None = None,
    harness: Literal["codex", "pi"] = "codex",
) -> tuple[TeamWorker, WorkerClaim, FakePersonalClient]:
    ulid = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    attempt_id = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
    run_id = "01ARZ3NDEKTSV4RRFFQ69G5FAX"
    process = ProcessIdentity(
        host_id="host",
        boot_id="boot",
        pid_namespace=None,
        pid=1234,
        start_time=5678,
        leads_group=True,
    )
    provider = FirstAgentProvider(
        selection_id=ulid,
        selection_revision=1,
        implementation_version=PI_SUITE_VERSION if harness == "pi" else CODEX_VERSION,
    )
    installation = FirstAgentInstallation(
        execution_domain_id="domain-1",
        runtime=provider,
        vcs=provider,
        harness=provider,
    )
    registration = WorkerRegistration(
        name="team-worker",
        incarnation_id="inc-1",
        runtime=runtime_name,
        execution_domain_id="domain-1",
        version="0.1.0",
        capacity=1,
        process=process,
    )
    grant = GrantBinding(
        dispatcher_id="disp-1",
        worker_id="team-worker",
        incarnation_id="inc-1",
        lease_epoch=1,
        execution_domain_id="domain-1",
        process=process,
    )
    history = GrantHistorySnapshot(
        version=1,
        namespace_id="ns-1",
        attempt_id=attempt_id,
        execution_domain_id="domain-1",
        upper_epoch=1,
        count=1,
        digest=chain_step(
            chain_seed(
                GRANT_HISTORY_LABEL,
                "ns-1",
                attempt_id,
                "domain-1",
            ),
            record_bytes(grant),
        ),
    )
    price = PriceRevision(
        id="price-1",
        namespace_id=None,
        effective_from=AT,
        version=1,
        normalization_version=1,
        prices={},
    )
    claim = WorkerClaim(
        attempt_id=attempt_id,
        run_id=run_id,
        namespace_id="ns-1",
        node_path="classify",
        dispatcher_id="disp-1",
        mode="execute",
        lease_epoch=1,
        lease_until=AT + timedelta(seconds=120),
        execution_domain_id="domain-1",
        process=process,
        current_grant=grant,
        grant_history=history,
        deadline=DeadlineEnvelope(version=1, value=None),
        execution_request=None,
        handle=None,
        acknowledged_segment_offset=0,
        permitted_actions=("seal_request",),
        params=OpaqueObject(PARAMS),
        resolved_config=OpaqueObject(
            {
                "harness": harness,
                "prompt": "Classify",
                "workspace": {"repo": "local"},
                "tool_policy": {"deny": ["*"]},
                "output_schema": {
                    "type": "object",
                    "properties": {k: {"type": "string"} for k in ANSWER},
                    "required": list(ANSWER),
                    "additionalProperties": False,
                },
            }
        ),
        execution_context=ClaimExecutionContext(
            version=1,
            kind="agent",
            graph_version_id=ulid,
            execution_contract_digest="a" * 64,
            execution_semantics="kora.execution.v1",
            runtime="local",
            vcs="git",
            protected_paths=(),
            retry_policy=OpaqueObject({}),
        ),
        input_bindings=OpaqueObject(
            {
                "data": {
                    "source": "run_parameter",
                    "run_id": run_id,
                    "path": [],
                }
            }
        ),
        output_contract=(),
        limits=OpaqueObject({"stall_after_us": "60000000"}),
        secret_aliases=OpaqueObject({}),
        resources=(),
        price_table_id=price.id,
        price_table=price,
        execution_policy=OpaqueObject(
            {
                "values": {
                    "namespace": {},
                    "node": {"tool_policy": {"deny": ["*"]}},
                },
                "semantics": "kora.execution.v1",
            }
        ),
    )
    client = FakePersonalClient(history)
    clock = FakeClock()

    async def authorize(item: WorkerClaim, digest: str) -> None:
        return None

    worker_instance = TeamWorker(
        installation=installation,
        registration=registration,
        execution=TeamExecution(
            harness=harness,
            runtime=runtime_name,
            worker_id=registration.name,
            incarnation_id=registration.incarnation_id,
            execution_domain_id=registration.execution_domain_id,
            namespace_id=history.namespace_id,
            confirmed=lambda: True,
        ),
        supervisor=FakeSupervisor(
            scope,
            harness=harness,
            version=provider.implementation_version,
            request_digest=request_digest,
        ),
        channel=PersonalChannel(harness=harness),
        client=cast(PersonalClient, client),
        claims=cast(KoraClient, object()),
        clock=clock,
        identifiers=IdentifierGenerator(clock.now),
        stop=asyncio.Event(),
        dispatch=authorize,
    )
    return worker_instance, claim, client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_name", "scope"),
    [
        ("docker", EvidenceScope.CONTAINER_CGROUP_V2),
        ("local", EvidenceScope.LEADER_GROUP_ENV_SWEEP),
    ],
)
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_team_worker_accepts_matching_runtime_scope(
    harness: Literal["codex", "pi"],
    runtime_name: str,
    scope: EvidenceScope,
) -> None:
    worker_instance, claim, client = make_team_worker(
        runtime_name, scope, harness=harness
    )

    await worker_instance.execute(claim)

    assert len(client.heartbeats) == 2
    assert not worker_instance.stop.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime_name", "scope", "digest"),
    [
        ("docker", EvidenceScope.CONTAINER_CGROUP_V2, "sha256:" + "0" * 64),
        ("docker", EvidenceScope.LEADER_GROUP, None),
        ("docker", EvidenceScope.LEADER_GROUP_ENV_SWEEP, None),
        ("local", EvidenceScope.CONTAINER_CGROUP_V2, None),
    ],
)
async def test_team_worker_refuses_mismatched_runtime_scope_or_digest(
    runtime_name: str,
    scope: EvidenceScope,
    digest: str | None,
) -> None:
    worker_instance, claim, client = make_team_worker(
        runtime_name, scope, request_digest=digest
    )

    with pytest.raises(AgentExecutionRefused):
        await worker_instance.execute(claim)

    assert len(client.heartbeats) == 1
    assert worker_instance.stop.is_set()


@pytest.mark.asyncio
async def test_team_worker_refuses_another_harness_before_heartbeat() -> None:
    worker_instance, claim, client = make_team_worker(
        "local", EvidenceScope.LEADER_GROUP_ENV_SWEEP, harness="pi"
    )
    worker_instance.channel.harness = "codex"

    with pytest.raises(AgentExecutionRefused):
        await worker_instance.execute(claim)

    assert not client.heartbeats
    assert worker_instance.stop.is_set()
