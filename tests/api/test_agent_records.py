import asyncio
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.installed_worker import installed_worker_profile
from kora.api.run_result_route import RunResultUnavailable
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.db.artifact_reads import (
    ARTIFACT_JSON_MAX_DEPTH,
    PREVIEW_MAX_BYTES,
    read_artifact_detail,
)
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import artifact_version, attempt, run, usage_record, worker
from kora.engine.locks import TransitionLocks
from kora.ir import ErrorClass
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.ir.structured_json import encode_snapshot
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.app_server_usage import ConfirmedUsage, TokenCounts
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal_result import (
    PersonalResult,
    PersonalUsageSink,
    prepare_personal_result,
    source_digest,
)
from kora.plugins.harness.codex.terminal_result import TerminalResult
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.protocols.authentication import NamespaceGrant, Principal
from kora.protocols.evidence import (
    ClosureEvidence,
    EvidenceScope,
    NormalCompletionQuiescence,
)
from kora.protocols.harness import OutputCandidate, ResultData
from kora.protocols.storage_models import ContentRef
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.agent_artifacts import (
    AgentArtifact,
    AgentArtifactError,
    AgentArtifacts,
)
from kora.standalone.agent_records import AgentRecords
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.scheduler_claim_support import (
    SchedulerClaimSetup,
    promote_and_admit_agent,
    scheduler_claim_setup,
)
from tests.api.support import api_capture, client_for, storage_dir
from tests.cli.test_compile_command import compile_json
from tests.db.closing import ConnectionLedger
from tests.db.seed import START
from tests.engine.graph_output_cases import child
from tests.engine.heartbeat_support import self_closure

__all__ = ["api_capture", "preparer", "storage_dir"]


def result_for(
    claim: WorkerClaim, request_digest: str, *, counted: bool = True
) -> PersonalResult:
    sink = PersonalUsageSink()
    events = CodexUsageEvents(
        sink,
        message_id="codex-chatgpt-turn",
        next_stamp=lambda: UsageStamp("observed", 1),
        billing_class="subscription",
        model="fixture",
    )
    counts = TokenCounts(100, 20, 30, 10, 4) if counted else None
    if counts is not None:
        events.observe(ConfirmedUsage(counts, START, False))
    outcome = ResultData(
        subtype="codex_completed", is_error=False, terminal_reason=None
    )
    candidate = OutputCandidate(
        source="result_text",
        value={"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "billing"},
    )
    terminal = TerminalResult(outcome, None, None, candidate, None)
    return prepare_personal_result(
        ChatGPTTurn("fixture", terminal, counts, False),
        sink.ledger,
        attempt_id=claim.attempt_id,
        node_path=claim.node_path,
        worker_id=claim.current_grant.worker_id,
        price=claim.price_table,
        duration_ms=25,
        request_digest=request_digest,
    )


@dataclass(frozen=True)
class Case:
    records: AgentRecords
    claim: WorkerClaim
    artifacts: tuple[AgentArtifact, AgentArtifact]
    result: PersonalResult
    setup: SchedulerClaimSetup
    principal: Principal
    descriptor: ClaimRequestDescriptor
    execution: AgentExecution

    async def publish(self, connection: AsyncConnection) -> None:
        await self.records.publish(
            connection,
            self.claim,
            self.artifacts,
            source_binding_digest=self.result.source_binding_digest,
        )

    async def save_usage(self, connection: AsyncConnection) -> None:
        now = self.records.clock.now()
        current = self.claim.attempt_id
        for row in self.result.usage:
            fields = row.model_dump(mode="json")
            fields.update(
                observed_at=row.observed_at,
                attempt_id=current,
                worker_id=self.claim.current_grant.worker_id,
                dispatcher_id=self.claim.dispatcher_id,
                source={"private": "raw-usage-marker"},
                normalization_version=1,
                created_at=now,
                updated_at=now,
                id=self.records.identifiers.new(),
            )
            await connection.execute(insert(usage_record).values(**fields))
        await connection.execute(
            update(attempt)
            .where(attempt.c.id == current)
            .values(
                usage_coverage=self.result.usage_coverage.model_dump(mode="json"),
            )
        )

    async def close(self) -> None:
        runtime = NormalCompletionQuiescence(
            kind="normal_completion",
            attempt_id=self.claim.attempt_id,
            execution_domain_id=self.claim.execution_domain_id,
            record_ref="complete",
            observed_at=self.records.clock.now(),
            scope=EvidenceScope.LEADER_GROUP_ENV_SWEEP,
        )
        heartbeat = WorkerHeartbeat(
            dispatcher_id=self.claim.dispatcher_id,
            lease_epoch=self.claim.lease_epoch,
            grant_history_complete=self.claim.grant_history,
            evidence=ClosureEvidence(
                runtime=runtime,
                dispatchers=(self_closure(self.claim),),
                publication=None,
            ),
        )
        async with KoraClient(
            "http://127.0.0.1", BEARER, asgi_app=self.setup.app
        ) as client:
            await client.heartbeat_attempt(self.claim.attempt_id, heartbeat)

    async def finish(self) -> None:
        await self.execution.seal(self.claim, self.principal, self.descriptor)
        async with self.records.database.transaction() as connection:
            await self.save_usage(connection)
        await self.close()
        await self.execution.complete(
            self.claim,
            self.principal,
            self.descriptor,
            self.artifacts,
            self.result.source_binding_digest,
            None,
        )


@pytest_asyncio.fixture
async def case(
    storage_dir: Path,
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> Case:
    setup = await scheduler_claim_setup(
        database,
        preparer,
        api_capture,
        harness="codex",
        namespace="default",
        with_heartbeat=True,
    )
    setup = replace(setup, processor=replace(setup.processor, initial_root_only=True))
    headers = {"Authorization": str(setup.user.request.authorization)}
    base = "/api/v1/namespaces/default/graphs/feedback"
    compiled = await compile_json(Path("examples/feedback/graph.py").resolve())
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    async with client_for(setup.app) as operator:
        publication = await operator.post(
            f"{base}/versions",
            json={"graph": "feedback", "ir": ir, "resources": []},
            headers=headers,
        )
        assert publication.status_code == 201
        deployed = DeployResponse.model_validate(publication.json())
        params = {
            "M1": "Late",
            "M2": "Billed twice",
            "M3": "Lost parcel",
            "M4": "No refund",
        }
        start = await operator.post(
            f"{base}/runs",
            json={"params": params},
            headers=headers | {"Idempotency-Key": "artifact-run"},
        )
        assert start.status_code == 201
        accepted = AcceptedRun.model_validate(start.json())
        await promote_and_admit_agent(
            setup, accepted, deployed, key="artifact-run", node_path="triage"
        )
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as client:
        registered = await client.register_worker(setup.registration)
        claim = (await client.claim_worker(registered.worker_id, setup.request)).claim
        assert claim is not None
    async with database.read_transaction() as reader:
        token_id = await reader.scalar(
            select(worker.c.token_id).where(worker.c.id == registered.worker_id)
        )
    assert isinstance(token_id, str)
    principal = Principal(
        token_id=token_id,
        kind="service",
        owner=registered.worker_id,
        runtime="local",
        namespaces=(
            NamespaceGrant(namespace_id=claim.namespace_id, transcripts=False),
        ),
        approve=False,
        platform=False,
    )
    context = replace(
        context_for(api_capture),
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
    )
    store = AgentArtifacts(storage_dir / "store")
    descriptor = await store.save_request(context, claim, b'{"sealed":true}')
    result = result_for(claim, descriptor.digest)
    artifacts = await store.save(
        replace(context, request_digest=descriptor.digest),
        claim,
        result.summary,
        result.session,
        model=result.model,
        source_binding_digest=result.source_binding_digest,
    )
    records = AgentRecords(
        database, store, setup.clock, IdentifierGenerator(setup.clock.now)
    )
    profile = installed_worker_profile("1", heartbeat=True)
    assert profile is not None
    execution = AgentExecution(
        database, setup.clock, records.identifiers, profile.limits, records
    )
    return Case(
        records, claim, artifacts, result, setup, principal, descriptor, execution
    )


@pytest.mark.asyncio
async def test_pair_is_atomic_and_read_uses_persisted_usage_without_source(
    case: Case, database: Database
) -> None:
    ledger = ConnectionLedger(database)
    records, claim = case.records, case.claim
    scope = (claim.namespace_id, claim.run_id)
    before = await records.read(*scope)

    await case.finish()
    result = await records.read(*scope)
    other = await records.read("0" * 26, claim.run_id)

    assert before is other is None
    assert result is not None
    assert result.run_id == "run_" + claim.run_id
    assert result.graph_version_id == "gv_" + claim.execution_context.graph_version_id
    assert result.node_path == claim.node_path
    assert result.attempt_id == "att_" + claim.attempt_id
    assert result.output == case.result.summary
    assert result.usage_coverage == case.result.usage_coverage
    assert result.usage == case.result.usage
    assert "raw-usage-marker" not in result.model_dump_json()
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["exact", "oversized", "deep", "nul"])
async def test_published_summary_preview_bounds(
    case: Case, database: Database, boundary: str
) -> None:
    claim = case.claim
    summary, session = case.artifacts
    text = "Ж" * ((PREVIEW_MAX_BYTES - len(b'{"text":""}')) // 2) + "x"
    value: JsonObject = {"text": text}
    data = encode_snapshot(value)
    assert len(data) == PREVIEW_MAX_BYTES
    if boundary == "oversized":
        data = encode_snapshot({"text": text + "x"})
    elif boundary == "deep":
        data = (
            b'{"text":'
            + b"[" * ARTIFACT_JSON_MAX_DEPTH
            + b"]" * ARTIFACT_JSON_MAX_DEPTH
            + b"}"
        )
    elif boundary == "nul":
        data = encode_snapshot({"text": "\x00"})
    digest = sha256(data).hexdigest()
    ref = ContentRef.model_validate_json(summary.storage_ref)
    address = ref.address.model_copy(update={"payload_digest": "sha256:" + digest})
    content = ref.model_copy(update={"address": address, "total_size": len(data)})
    changed = replace(
        summary,
        digest=digest,
        payload_digest=digest,
        size=len(data),
        payload=data,
        storage_ref=content.canonical_bytes().decode("ascii"),
    )
    binding = source_digest(
        claim.attempt_id,
        claim.node_path,
        case.descriptor.digest,
        case.result.model,
        digest,
        session.digest,
    )
    await case.execution.seal(claim, case.principal, case.descriptor)

    async with database.transaction() as connection:
        await TransitionLocks(connection).acquire_run(claim.run_id)
        await case.save_usage(connection)
        await case.records.publish(
            connection, claim, (changed, session), source_binding_digest=binding
        )
    async with database.read_transaction() as reader:
        row = (
            await reader.execute(
                select(artifact_version.c.id, artifact_version.c.inline).where(
                    artifact_version.c.output_name == "summary"
                )
            )
        ).one()
        detail = await read_artifact_detail(
            reader, claim.namespace_id, row.id, include_preview=True
        )

    assert detail is not None
    assert detail.summary.payload_digest == digest
    assert detail.summary.size == len(data)
    assert detail.preview_source == ("inline" if boundary == "exact" else None)
    assert detail.preview == row.inline == (value if boundary == "exact" else None)
    assert detail.preview_redacted is False
    assert detail.preview_truncated is False


@pytest.mark.asyncio
async def test_cancelled_and_invalid_publication_leave_no_records(
    case: Case, database: Database
) -> None:
    ledger = ConnectionLedger(database)
    ready = asyncio.Event()
    summary, session = case.artifacts
    await case.execution.seal(case.claim, case.principal, case.descriptor)

    async def pending() -> None:
        async with database.transaction() as connection:
            await TransitionLocks(connection).acquire_run(case.claim.run_id)
            await case.publish(connection)
            with pytest.raises(RunResultUnavailable):
                await case.publish(connection)
            ready.set()
            await asyncio.Future[None]()

    async with database.transaction() as connection:
        await TransitionLocks(connection).acquire_run(case.claim.run_id)
        await case.save_usage(connection)
        for changed in (
            replace(summary, attempt_id="other"),
            replace(summary, contract_digest="f" * 64),
            replace(summary, storage_ref=session.storage_ref),
            replace(summary, payload=None),
            replace(summary, payload=b"{}"),
            replace(summary, payload=b"x" * summary.size),
        ):
            with pytest.raises(RunResultUnavailable):
                await replace(case, artifacts=(changed, session)).publish(connection)
        changed_session = replace(session, payload=b"{}")
        with pytest.raises(RunResultUnavailable):
            await replace(case, artifacts=(summary, changed_session)).publish(
                connection
            )
        changed_claim = case.claim.model_copy(update={"output_contract": ()})
        with pytest.raises(RunResultUnavailable):
            await replace(case, claim=changed_claim).publish(connection)
    task = asyncio.create_task(pending())
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with database.read_transaction() as reader:
        count = await reader.scalar(select(func.count()).select_from(artifact_version))

    assert count == 0
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_inconsistent_source_usage_and_partial_pair_are_unavailable(
    case: Case, database: Database
) -> None:
    records, claim = case.records, case.claim
    await case.finish()
    summary = artifact_version.c.output_name == "summary"
    ledger = ConnectionLedger(database)

    async with database.transaction() as connection:
        await connection.execute(update(usage_record).values(output_tokens=11))
    with pytest.raises(RunResultUnavailable):
        await records.read(claim.namespace_id, claim.run_id)
    async with database.transaction() as connection:
        await connection.execute(update(usage_record).values(output_tokens=10))
        validation = await connection.scalar(
            select(artifact_version.c.validation_result).where(summary)
        )
        assert isinstance(validation, dict)
        await connection.execute(
            update(artifact_version)
            .where(summary)
            .values(validation_result={**validation, "source_binding_digest": "f" * 64})
        )
    with pytest.raises(RunResultUnavailable):
        await records.read(claim.namespace_id, claim.run_id)
    async with database.transaction() as connection:
        await connection.execute(
            update(artifact_version).values(
                validation_result={**validation, "source_binding_digest": "f" * 64}
            )
        )
    with pytest.raises(RunResultUnavailable):
        await records.read(claim.namespace_id, claim.run_id)
    async with database.transaction() as connection:
        await connection.execute(
            update(artifact_version).values(validation_result=validation)
        )
        await connection.execute(delete(artifact_version).where(summary))
    with pytest.raises(RunResultUnavailable):
        await records.read(claim.namespace_id, claim.run_id)

    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_unauthorized_seal_and_unverified_completion_cannot_publish(
    case: Case, database: Database
) -> None:
    execution, claim, descriptor = case.execution, case.claim, case.descriptor
    ledger = ConnectionLedger(database)
    other = case.principal.model_copy(update={"token_id": "foreign"})
    stale = claim.model_copy(update={"lease_epoch": claim.lease_epoch + 1})
    altered = descriptor.model_copy(update={"retention_class": "transcripts"})

    with pytest.raises(AgentExecutionRefused):
        await execution.seal(claim, other, descriptor)
    with pytest.raises(AgentExecutionRefused):
        await execution.seal(stale, case.principal, descriptor)
    await execution.seal(claim, case.principal, descriptor)
    async with database.transaction() as connection:
        await case.save_usage(connection)
    with pytest.raises(AgentExecutionRefused):
        await execution.seal(claim, case.principal, descriptor)
    with pytest.raises(AgentExecutionRefused):
        await execution.complete(
            claim,
            case.principal,
            descriptor,
            case.artifacts,
            case.result.source_binding_digest,
            None,
        )
    await case.close()
    with pytest.raises(AgentExecutionRefused):
        await execution.complete(
            claim, case.principal, altered, None, None, ErrorClass.HARNESS_ERROR
        )
    await execution.complete(
        claim, case.principal, descriptor, None, None, ErrorClass.HARNESS_ERROR
    )
    async with database.read_transaction() as reader:
        count = await reader.scalar(select(func.count()).select_from(artifact_version))
        status = await reader.scalar(
            select(run.c.status).where(run.c.id == claim.run_id)
        )

    assert count == 0
    assert status == "failed"
    assert await case.records.read(claim.namespace_id, claim.run_id) is None
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_changed_output_usage_or_request_cannot_publish(
    case: Case, database: Database, api_capture: Capture
) -> None:
    claim, result = case.claim, case.result
    await case.execution.seal(claim, case.principal, case.descriptor)
    ctx = replace(
        context_for(api_capture),
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
        request_digest=case.descriptor.digest,
    )
    different = await case.records.storage.save_request(ctx, claim, b'{"other":true}')
    coverage = result.usage_coverage.model_dump(mode="json")

    with pytest.raises(AgentArtifactError):
        await case.records.storage.save(
            ctx,
            claim,
            {**result.summary, "M1": "billing"},
            result.session,
            model=result.model,
            source_binding_digest=result.source_binding_digest,
        )
    async with database.transaction() as connection:
        await TransitionLocks(connection).acquire_run(claim.run_id)
        await case.save_usage(connection)
        await connection.execute(update(usage_record).values(output_tokens=11))
        with pytest.raises(RunResultUnavailable):
            await case.publish(connection)
        await connection.execute(update(usage_record).values(output_tokens=10))
        await connection.execute(
            update(attempt).values(
                usage_coverage={**coverage, "observation_id": "different"}
            )
        )
        with pytest.raises(RunResultUnavailable):
            await case.publish(connection)
        await connection.execute(
            update(attempt).values(
                usage_coverage=coverage,
                execution_request=different.model_dump(mode="json"),
            )
        )
        with pytest.raises(RunResultUnavailable):
            await case.publish(connection)
        count = await connection.scalar(
            select(func.count()).select_from(artifact_version)
        )

    assert count == 0


@pytest.mark.asyncio
async def test_model_binding_survives_missing_counts(
    case: Case, database: Database, api_capture: Capture
) -> None:
    claim = case.claim
    result = result_for(claim, case.descriptor.digest, counted=False)
    ctx = replace(
        context_for(api_capture),
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
        request_digest=case.descriptor.digest,
    )
    artifacts = await case.records.storage.save(
        ctx,
        claim,
        result.summary,
        result.session,
        model=result.model,
        source_binding_digest=result.source_binding_digest,
    )

    await replace(case, result=result, artifacts=artifacts).finish()
    saved = await case.records.read(claim.namespace_id, claim.run_id)
    async with database.transaction() as connection:
        validation = await connection.scalar(
            select(artifact_version.c.validation_result).limit(1)
        )
        assert isinstance(validation, dict)
        await connection.execute(
            update(artifact_version).values(
                validation_result={**validation, "model": "other"}
            )
        )
    with pytest.raises(RunResultUnavailable):
        await case.records.read(claim.namespace_id, claim.run_id)

    assert saved is not None
    assert saved.usage == ()
    assert saved.usage_coverage.completeness == "unavailable"


async def failed_turn(case: Case, api_capture: Capture) -> Case:
    claim, result = case.claim, case.result
    context = replace(
        context_for(api_capture),
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
        request_digest=case.descriptor.digest,
    )
    changed = deepcopy(result.session)
    child(changed, "metadata")["stop_reason"] = "failed"
    binding = source_digest(
        claim.attempt_id,
        claim.node_path,
        case.descriptor.digest,
        result.model,
        case.artifacts[0].digest,
        sha256(encode_snapshot(changed)).hexdigest(),
    )
    artifacts = await case.records.storage.save(
        context,
        claim,
        result.summary,
        changed,
        model=result.model,
        source_binding_digest=binding,
    )
    return replace(
        case,
        artifacts=artifacts,
        result=replace(result, session=changed, source_binding_digest=binding),
    )


@pytest.mark.asyncio
async def test_failed_turn_cannot_publish_even_with_matching_digests(
    case: Case, database: Database, api_capture: Capture
) -> None:
    await case.execution.seal(case.claim, case.principal, case.descriptor)
    changed = await failed_turn(case, api_capture)
    async with database.transaction() as writer:
        await TransitionLocks(writer).acquire_run(case.claim.run_id)
        await case.save_usage(writer)

        with pytest.raises(RunResultUnavailable):
            await changed.publish(writer)
        count = await writer.scalar(select(func.count()).select_from(artifact_version))

    assert count == 0
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_failed_turn_cannot_be_read_as_a_saved_success(
    case: Case, database: Database, api_capture: Capture
) -> None:
    await case.finish()
    changed = await failed_turn(case, api_capture)
    claim, session = changed.claim, changed.artifacts[1]
    async with database.transaction() as writer:
        validation = await writer.scalar(
            select(artifact_version.c.validation_result).limit(1)
        )
        assert isinstance(validation, dict)
        await writer.execute(
            update(artifact_version).values(
                validation_result={
                    **validation,
                    "session_digest": session.digest,
                    "source_binding_digest": changed.result.source_binding_digest,
                }
            )
        )
        await writer.execute(
            update(artifact_version)
            .where(artifact_version.c.output_name == "session")
            .values(
                digest=session.digest,
                payload_digest=session.payload_digest,
                size=session.size,
                storage_ref=session.storage_ref,
            )
        )

    with pytest.raises(RunResultUnavailable):
        await case.records.read(claim.namespace_id, claim.run_id)

    assert database.units_in_flight() == 0
    assert database.writer_is_free()
