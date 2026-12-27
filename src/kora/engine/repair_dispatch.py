import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database
from kora.db.identifiers import Clock, is_identifier
from kora.db.tables import approval_request, node_instance, run, wait
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.transactions import writer_transaction
from kora.engine.bound_approval import (
    BoundApprovalConflict,
    BoundApprovalRecord,
    DraftActionObservation,
    PendingHeadObservation,
    PublicationStage,
    RepairPublication,
    bounded_observation_document,
    read_bound_approval,
)
from kora.engine.draft_change_request import ApprovedDraft, approved_draft
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.locks import TransitionLocks
from kora.engine.repair_plan import (
    DraftIntent,
    DraftOperation,
    DraftReply,
    RepairPlan,
    repair_evidence_matches,
)
from kora.ir.node import ErrorClass
from kora.protocols.draft_action import ActionReason

RESERVATION_LIFETIME = timedelta(minutes=1)


@dataclass(frozen=True, slots=True, repr=False)
class PendingDispatch:
    approval: BoundApprovalRecord
    intent: DraftIntent
    operation: DraftOperation
    reserved: PendingHeadObservation
    write_until: datetime | None


def _result(
    item: BoundApprovalRecord,
    intent: DraftIntent,
    stage: PublicationStage,
    now: datetime,
    *,
    outcome: DraftReply | None = None,
    pushed: bool = False,
    attempted: bool = False,
) -> tuple[RepairPublication, DraftActionObservation]:
    status = outcome.status if outcome is not None else "unknown"
    reason: ActionReason
    number = outcome.number if outcome is not None else None
    if status == "created":
        reason = "draft_created"
    elif status == "observed":
        reason = "reconciled_after_unknown"
    elif status == "refused":
        reason = "precreate_conflict"
    else:
        reason = "create_outcome_unknown" if attempted else "precreate_unresolved"
    return (
        RepairPublication(
            stage=stage, push_account_id=intent.account if pushed else None
        ),
        DraftActionObservation(
            approval_id=item.item.id,
            bound_commit_sha=item.item.bound_commit_sha,
            intent_digest=intent.digest,
            create_attempted=attempted,
            create_in_progress=stage == "creating",
            acknowledged_create=status == "created",
            status="created"
            if status == "created"
            else "reconciled"
            if status == "observed"
            else "refused"
            if status == "refused"
            else "unknown",
            observed_head_sha=item.item.bound_commit_sha,
            external_id=intent.repository if number is not None else None,
            number=number,
            url=None if outcome is None else outcome.url,
            reason=reason,
            error_class=ErrorClass.ARTIFACT_INVALID if status == "refused" else None,
            observed_at=now,
        ),
    )


async def _save(
    writer: AsyncConnection,
    record: BoundApprovalRecord,
    previous: PendingHeadObservation,
    result: tuple[RepairPublication, DraftActionObservation],
) -> PendingHeadObservation:
    state, action = result
    document = PendingHeadObservation.model_validate(
        {
            **previous.model_dump(mode="json"),
            "repair_publication": state,
            "draft_action": action,
        }
    )
    saved = await writer.scalar(
        update(wait)
        .where(
            wait.c.id == record.wait_id,
            wait.c.node_instance_id == record.node_id,
            wait.c.status == "resolved",
        )
        .values(
            observation=bounded_observation_document(document),
            updated_at=action.observed_at,
        )
        .returning(wait.c.id)
    )
    if saved != record.wait_id:
        raise BoundApprovalConflict("repair outcome changed")
    return document


async def _write_until(
    writer: AsyncConnection,
    record: BoundApprovalRecord,
    draft: ApprovedDraft,
    clock: Clock,
) -> datetime | None:
    scope, item = record.scope, record.item
    if (
        not draft.active
        or item.deadline is None
        or clock() >= item.deadline
        or sha256(draft.reviewer.encode()).hexdigest()
        == item.bound_digests["repair.initiator"]
    ):
        return None
    try:
        expiry = await TeamDirectory().reviewer_expiry(
            writer, draft.reviewer, scope.namespace_id, None, lock=True
        )
        await GraphAccounts().guard_claim(
            writer, scope.namespace_id, scope.graph_id, record.run_id
        )
    except (GraphAccountRejected, TeamAuthorityInvalid):
        return None
    return min(expiry, item.deadline) if expiry is not None else None


async def _reserve(
    writer: AsyncConnection,
    namespace_id: str,
    run_id: str,
    plan: RepairPlan,
    clock: Clock,
) -> PendingDispatch | bool | None:
    publisher = plan.publisher
    if publisher is None:
        return None
    rows = (
        await writer.scalars(
            select(approval_request.c.id)
            .select_from(
                run.join(node_instance, node_instance.c.run_id == run.c.id).join(
                    approval_request,
                    approval_request.c.node_instance_id == node_instance.c.id,
                )
            )
            .where(
                run.c.id == run_id,
                run.c.namespace_id == namespace_id,
                run.c.graph_version_id == plan.version_id,
                run.c.idempotency_key == plan.key,
                run.c.needs_scheduling,
                run.c.status == "running",
                node_instance.c.kind == "human_input",
                approval_request.c.status == "approved",
                approval_request.c.bound_commit_sha.is_not(None),
            )
            .limit(2)
        )
    ).all()
    if len(rows) != 1 or not isinstance(rows[0], str) or not is_identifier(rows[0]):
        return None
    approval_id = rows[0]
    record = await read_bound_approval(writer, namespace_id, approval_id)
    draft = await approved_draft(writer, namespace_id, approval_id)
    if record is None or draft is None or record.run_id != run_id:
        return None
    item, current = record.item, draft.observation
    ref = item.target_ref
    if (
        not repair_evidence_matches(item)
        or item.form.get("kind") != "local_repair"
        or item.form.get("destination") != publisher.destination
        or item.bound_digests.get("repair.check") != plan.check_digest
        or item.observed_head_sha != item.bound_commit_sha
        or item.revision() != draft.revision
        or ref is None
        or ref.repo != plan.repo
        or ref.changed_paths != (plan.path,)
        or ref.base_commit != plan.base
    ):
        return None
    intent = publisher.prepare(item)
    previous, action = current.repair_publication, current.draft_action
    operation: DraftOperation
    if previous is None:
        if action is not None:
            return None
        operation = "publish"
    else:
        if (
            action is None
            or action.approval_id != approval_id
            or action.intent_digest != intent.digest
            or previous.stage == "closed"
        ):
            return None
        if previous.stage in ("publishing", "creating"):
            if clock() - action.observed_at < RESERVATION_LIFETIME:
                return False
            if previous.stage == "publishing":
                await _save(
                    writer, record, current, _result(record, intent, "closed", clock())
                )
                return True
        if previous.push_account_id != intent.account:
            return None
        if previous.stage in ("creating", "lookup"):
            return PendingDispatch(record, intent, "lookup", current, None)
        operation = "create"
    until = await _write_until(writer, record, draft, clock)
    if until is None or clock() >= until:
        await _save(
            writer,
            record,
            current,
            _result(
                record,
                intent,
                "closed",
                clock(),
                pushed=operation == "create",
                outcome=DraftReply("refused"),
            ),
        )
        return True
    reserved = await _save(
        writer,
        record,
        current,
        _result(
            record,
            intent,
            "publishing" if operation == "publish" else "creating",
            clock(),
            pushed=operation == "create",
            attempted=operation == "create",
        ),
    )
    return PendingDispatch(record, intent, operation, reserved, until)


async def _record(
    writer: AsyncConnection, work: PendingDispatch, outcome: DraftReply, clock: Clock
) -> None:
    record, intent, operation = work.approval, work.intent, work.operation
    await TransitionLocks(writer).acquire_run(record.run_id)
    draft = await approved_draft(writer, record.scope.namespace_id, record.item.id)
    if (
        draft is None
        or draft.revision != record.revision
        or draft.observation != work.reserved
    ):
        raise BoundApprovalConflict("approved repair changed during publication")
    if operation == "lookup" and outcome.status != "observed":
        outcome = DraftReply("unknown")
    stage: PublicationStage = "closed"
    if operation == "publish" and outcome.status == "published":
        stage = "published"
    if operation == "create" and outcome.status == "unknown":
        stage = "lookup"
    await _save(
        writer,
        record,
        work.reserved,
        _result(
            record,
            intent,
            stage,
            clock(),
            outcome=outcome,
            pushed=operation != "publish" or outcome.status == "published",
            attempted=operation != "publish",
        ),
    )


async def advance_publication(
    database: Database,
    namespace_id: str,
    run_id: str,
    plan: RepairPlan,
    clock: Clock,
    deadline: float,
    stopped: Callable[[], bool],
) -> bool | None:
    """Advance one effect per scheduling pass. Only history lookup can repeat."""
    loop = asyncio.get_running_loop()

    def unavailable(until: datetime | None) -> bool:
        return (
            stopped()
            or loop.time() >= deadline
            or (until is not None and clock() >= until)
        )

    if unavailable(None):
        return False
    async with database.transaction(admission_deadline=deadline) as writer:
        if not await TransitionLocks(writer).acquire_run(run_id, wait=False):
            return False
        work = await _reserve(writer, namespace_id, run_id, plan, clock)
        if not isinstance(work, PendingDispatch):
            return work

        def check_reservation() -> None:
            if unavailable(work.write_until):
                raise BoundApprovalConflict("publication interrupted before commit")

        writer_transaction(writer).before_commit(check_reservation)
    if unavailable(work.write_until):
        return False
    try:
        async with asyncio.timeout_at(deadline):
            outcome = await work.intent.send(work.operation)
    except TimeoutError:
        if work.operation != "lookup":
            return False
        outcome = DraftReply("unknown")
    async with database.transaction() as writer:
        await _record(writer, work, outcome, clock)
    return True
