from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import insert, select, update

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.reads import has_physical_attempt
from kora.db.tables import artifact_version, attempt, node_instance
from kora.engine.agent_completion import AgentCompletionRefused, finish_agent
from kora.engine.attempt_heartbeats import heartbeat_attempt
from kora.engine.expiry_context import ExpiryContext
from kora.engine.heartbeat_context import HeartbeatContext, heartbeat_context
from kora.engine.heartbeat_evidence import HeartbeatEvidenceRejected
from kora.engine.outcome_records import RecordedOutcome, decode_outcome_record
from kora.ir import ErrorClass
from kora.ir.json import parse_json_object
from kora.protocols.evidence import (
    ClosureEvidence,
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.worker_claim_system import ClaimSystem
from tests.api.claim_support import admit_expiry_run
from tests.api.deployment_cases import evaluator
from tests.engine.claim_support import WORKER_BYTES, ClaimCase, claim_case, state
from tests.engine.heartbeat_support import (
    HEARTBEAT_LIMITS,
    heartbeat_body,
    self_closure,
)
from tests.engine.test_attempt_heartbeats import sealed_request

__all__ = ["evaluator"]
REQUEST = "sha256:" + "ab" * 32
SOURCE = "ac" * 32
OUTPUTS = (("summary", "StructuredOutput"), ("session", "AgentSession"))


@asynccontextmanager
async def claimed(
    database: Database,
    evaluator: Evaluator,
    *,
    fault: str = "",
) -> AsyncGenerator[tuple[ExpiryContext, HeartbeatContext]]:
    case = await claim_case(database, evaluator)
    await admit_expiry_run(database, case, "1s" if fault == "deadline" else "1h")
    decision = await case.claim(database)
    assert decision.delivery is not None
    async with database.transaction() as connection:
        await connection.execute(
            update(node_instance)
            .where(node_instance.c.id == case.binding.node_id)
            .values(attempt_count=1)
        )
    async with closed_grant(
        database, case, decision.delivery.system, fault=fault
    ) as result:
        yield result


@asynccontextmanager
async def closed_grant(
    database: Database,
    case: ClaimCase,
    grant: ClaimSystem,
    *,
    fault: str = "",
    seal: bool = True,
    ordinary: bool = False,
) -> AsyncGenerator[tuple[ExpiryContext, HeartbeatContext]]:
    now = case.clock.now()
    closure = self_closure(grant)
    runtime: NormalCompletionQuiescence | TerminationReceipt | None = None
    if fault in ("not_started", "fake_runtime"):
        runtime = TerminationReceipt(
            kind="termination",
            attempt_id=grant.attempt_id,
            execution_domain_id=grant.execution_domain_id,
            evidence_ref="registry:result",
            retirement_id="retired",
            stopped_at=now,
            scope=EvidenceScope.FAKE_RUNTIME
            if fault == "fake_runtime"
            else EvidenceScope.NO_RUNNER_STARTED,
        )
    elif fault != "no_shutdown":
        runtime = NormalCompletionQuiescence(
            kind="normal_completion",
            attempt_id=grant.attempt_id,
            execution_domain_id=grant.execution_domain_id,
            record_ref="registry:result",
            observed_at=now,
            scope=EvidenceScope.LEADER_GROUP_ENV_SWEEP
            if ordinary or fault in ("open_dispatcher", "unverified")
            else EvidenceScope.LEADER_GROUP,
        )
    evidence = ClosureEvidence(
        runtime=runtime,
        dispatchers=()
        if fault == "open_dispatcher"
        else (
            closure.model_copy(
                update={
                    "quiescence": closure.quiescence.model_copy(
                        update={"closed_at": now}
                    )
                }
            ),
        ),
        publication=None,
    )
    body = heartbeat_body(grant).model_copy(
        update={
            "evidence": evidence,
            "grant_history_complete": None
            if fault == "unverified"
            else grant.grant_history,
        }
    )
    async with database.transaction() as connection:
        authority = replace(
            await case.context(connection), attempt_bytes=HEARTBEAT_LIMITS.attempt_row
        )
        await authority.locks.acquire_scopes(authority.capacity_scopes("local"))
        if seal:
            await connection.execute(
                update(attempt)
                .where(attempt.c.id == grant.attempt_id)
                .values(execution_request=sealed_request())
            )
        await heartbeat_attempt(
            authority,
            grant.attempt_id,
            body,
            case.principal,
            HEARTBEAT_LIMITS,
            WORKER_BYTES,
            personal_codex=not ordinary and fault != "ordinary_heartbeat",
        )
        current = await heartbeat_context(
            connection,
            grant.attempt_id,
            body,
            case.principal,
            case.clock.now,
            HEARTBEAT_LIMITS,
            WORKER_BYTES,
            run_id=authority.run_id,
        )
        if fault == "deadline":
            case.clock.advance(1)
        if fault == "lease":
            case.clock.advance(120)
        yield authority, current


async def publish(
    authority: ExpiryContext,
    current: HeartbeatContext,
    fault: str = "",
    *,
    digests: dict[str, str] | None = None,
) -> None:
    now = authority.clock()
    for name, kind in OUTPUTS:
        if fault == "missing" and name == "session":
            continue
        validation = {
            "outcome": "valid",
            "source_binding_digest": "0" * 64
            if fault == "mismatch" and name == "session"
            else SOURCE,
            "attempt_id": current.attempt.id,
            "worker_id": current.grant.worker_id,
            "summary_digest": "a" * 64,
            "session_digest": "b" * 64,
        }
        digest = validation[f"{name}_digest"]
        await authority.connection.execute(
            insert(artifact_version).values(
                id=authority.identifiers.new(),
                run_id=authority.run_id,
                node_instance_id=current.node.id,
                attempt_id=current.attempt.id,
                output_name="summary" if fault == "duplicate" else name,
                type_name=kind,
                contract_digest="d" * 64 if digests is None else digests[name],
                validation_result=validation,
                digest_selection={"fields": [""]},
                digest=digest,
                storage_ref="ref",
                size=24,
                payload_digest=digest,
                status="staged" if fault == "not_published" else "published",
                payload_state="present",
                worker_id="other" if fault == "worker" else current.grant.worker_id,
                created_at=now,
                updated_at=now,
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "fault"),
    [
        (None, ""),
        (ErrorClass.ARTIFACT_INVALID, ""),
        (ErrorClass.INFRASTRUCTURE, ""),
        (ErrorClass.HARNESS_ERROR, ""),
        (ErrorClass.HARNESS_ERROR, "not_started"),
    ],
)
async def test_agent_completion_applies_verified_outcome_and_releases_capacity(
    database: Database, evaluator: Evaluator, error: ErrorClass | None, fault: str
) -> None:
    async with claimed(database, evaluator, fault=fault) as (authority, current):
        if error is None:
            await publish(authority, current)
        assert await has_physical_attempt(authority.connection, authority.run_id)

        await finish_agent(
            authority,
            current,
            request_digest=REQUEST,
            source_binding_digest=SOURCE if error is None else None,
            error=error,
        )
    rows = await state(database)
    async with database.read_transaction() as reader:
        physical = await has_physical_attempt(reader, authority.run_id)
    saved = rows["attempt"][0]
    payload, payload_state = saved["outcome_payload"], saved["outcome_payload_state"]
    assert payload is None or isinstance(payload, str)
    assert isinstance(payload_state, str)
    outcome = decode_outcome_record(
        parse_json_object(saved["outcome"]),
        payload,
        payload_state,
    )
    expected = "succeeded" if error is None else "failed"

    assert not physical
    assert (
        saved["status"]
        == rows["node_instance"][0]["status"]
        == rows["run"][0]["status"]
        == expected
    )
    assert saved["worker_id"] == current.grant.worker_id
    assert saved["execution_state"] == "stopped"
    assert saved["current_dispatcher_open"] is False
    assert saved["lease_owner"] is saved["lease_until"] is None
    assert rows["node_instance"][0]["current_attempt_id"] == current.attempt.id
    assert saved["error_class"] == error
    assert isinstance(outcome, RecordedOutcome)
    assert outcome.receipt.outcome == expected
    assert outcome.receipt.error_class is error
    assert outcome.receipt.reporting_dispatcher_id == current.grant.id
    assert {item["kind"] for item in rows["event"]} >= {
        "attempt.retired",
        "attempt.dispatcher_closed",
        f"attempt.{expected}",
        f"node.{expected}",
        f"run.{expected}",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "no_shutdown",
        "not_started",
        "open_dispatcher",
        "unverified",
        "lease",
        "deadline",
        "missing",
        "duplicate",
        "not_published",
        "mismatch",
        "worker",
        "request",
        "failed_with_outputs",
        "stale_node",
    ],
)
async def test_agent_completion_refusal_rolls_back_closure_and_outputs(
    database: Database, evaluator: Evaluator, fault: str
) -> None:
    failed = fault == "failed_with_outputs"

    async def apply() -> None:
        async with claimed(database, evaluator, fault=fault) as (authority, current):
            await publish(authority, current, fault)
            if fault == "stale_node":
                await authority.connection.execute(
                    update(node_instance).values(current_attempt_id=None)
                )
            await finish_agent(
                authority,
                current,
                request_digest="sha256:" + "0" * 64 if fault == "request" else REQUEST,
                source_binding_digest=None if failed else SOURCE,
                error=ErrorClass.HARNESS_ERROR if failed else None,
            )

    with pytest.raises(AgentCompletionRefused):
        await apply()
    rows = await state(database)
    async with database.read_transaction() as reader:
        outputs = await reader.scalar(select(artifact_version.c.id))

    assert rows["attempt"][0]["status"] == "claimed"
    assert rows["attempt"][0]["outcome"] is None
    assert rows["attempt_dispatcher"][0]["closed_at"] is None
    assert rows["node_instance"][0]["status"] == "queued"
    assert rows["run"][0]["status"] == "running"
    assert outputs is None


@pytest.mark.asyncio
async def test_ordinary_heartbeat_rejects_personal_process_group_evidence(
    database: Database, evaluator: Evaluator
) -> None:
    async def apply() -> None:
        async with claimed(database, evaluator, fault="ordinary_heartbeat"):
            pytest.fail("personal evidence accepted through an ordinary heartbeat")

    with pytest.raises(HeartbeatEvidenceRejected):
        await apply()
    rows = await state(database)

    assert rows["attempt"][0]["execution_state"] == "unknown"
    assert rows["attempt_dispatcher"][0]["closed_at"] is None
