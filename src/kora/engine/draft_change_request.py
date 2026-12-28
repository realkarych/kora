import asyncio
import re
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Final, Literal

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.completion import complete, finish_releasing
from kora.db.connection import Database
from kora.db.cost_reads import payload_projection
from kora.db.identifiers import is_identifier
from kora.db.tables import approval_request, node_instance, run, wait
from kora.db.types import POSTGRESQL, canonical_json, parse_json
from kora.engine.bound_approval import (
    APPROVAL_STATUS_INVALIDATED,
    APPROVAL_STATUS_PENDING,
    CANDIDATE_MOVED_CODE,
    DRAFT_ACTION_RESERVE_BYTES,
    ERROR_CODE_PATTERN,
    MAX_OBSERVATION_BYTES,
    WAIT_KIND_APPROVAL,
    WAIT_STATUS_CANCELLED,
    ApprovedHeadInvalid,
    BoundApprovalError,
    BoundApprovalInvalid,
    DraftActionObservation,
    HeadReader,
    PendingHeadObservation,
    bounded_observation_document,
    is_commit_sha,
    read_bound_approval,
    verify_approved_head,
)
from kora.engine.locks import TransitionLocks
from kora.engine.writer_mode import writable_postgres_transaction
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref import VcsRef, VcsRefValidationError
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.protocols.common import ProtocolContext
from kora.protocols.draft_action import ActionReason, safe_draft_url
from kora.protocols.errors import KoraProtocolError
from kora.protocols.vcs import (
    ChangeRequestDispatch,
    ChangeRequestFact,
    ChangeRequestGrantRejected,
    ChangeRequestIdentity,
    ChangeRequestResult,
    ChangeRequestSearch,
    VcsChangeRequests,
)

COMPONENT: str = CATALOG.register_component("engine")
DISPATCH_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.draft_change_request.finished",
        COMPONENT,
        Level.INFO,
        "a post-approval draft change request dispatch finished",
        {
            "status": FieldKind.STRING,
            "reason": FieldKind.STRING,
            "draft_confirmed": FieldKind.BOOLEAN,
        },
    )
)

APPROVAL_STATUS_APPROVED: Final[str] = "approved"
APPROVAL_STATUS_CANCELLED: Final[str] = "cancelled"
APPROVAL_STATUS_REJECTED: Final[str] = "rejected"
APPROVAL_STATUS_EXPIRED: Final[str] = "expired"
WAIT_STATUS_RESOLVED: Final[str] = "resolved"
WAIT_STATUS_EXPIRED: Final[str] = "expired"
MAX_RESPONSE_BYTES: Final[int] = 16_384
MAX_APPROVER_BYTES: Final[int] = 4_096
SAFE_ERROR_PATTERN: Final[re.Pattern[str]] = re.compile(ERROR_CODE_PATTERN)

ACTION_REASON = TypeAdapter(ActionReason)
GRANT_REFUSAL: Final = "vcs_binding_mismatch"
GRANT_REFUSAL_REASON: Final[ActionReason] = "precreate_unresolved"

DraftChangeRequestStatus = Literal["created", "observed", "refused", "unknown"]


class DraftChangeRequestError(ValueError):
    """Base error for post-approval draft change request dispatch failures."""


class DraftChangeRequestInvalid(DraftChangeRequestError):
    """Raised when dispatch inputs violate the draft change request contract."""


class DraftChangeRequestConflict(DraftChangeRequestError):
    """Raised when the target bound approval record is missing or inconsistent."""


@dataclass(frozen=True, slots=True)
class DraftChangeRequestOutcome:
    """Bounded outcome returned after verifying and dispatching a draft PR."""

    status: DraftChangeRequestStatus
    approval_id: str
    wait_id: str
    node_id: str
    run_id: str
    bound_commit_sha: str | None = None
    observed_head_sha: str | None = None
    identity: ChangeRequestIdentity | None = None
    fact: ChangeRequestFact | None = None
    error_class: ErrorClass | None = None
    reason: str | None = None
    acknowledged_create: bool = False
    reconciled: bool = False


@dataclass(frozen=True, slots=True)
class _DispatchSnapshot:
    approval_id: str
    wait_id: str
    node_id: str
    run_id: str
    bound_commit_sha: str
    observation: PendingHeadObservation
    revision: str


@dataclass(frozen=True, slots=True)
class _LoadedApproval:
    approval_id: str
    wait_id: str
    node_id: str
    run_id: str
    approval_status: str
    wait_status: str
    node_status: str
    run_status: str
    run_finished: bool
    run_deadline_expired: bool
    bound_commit_sha: str | None
    has_evaluation_error: bool
    response: object
    approver: object
    raw_observation: object
    revision: str | None


def _emit(status: DraftChangeRequestStatus, reason: str, draft_confirmed: bool) -> None:
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(
            DISPATCH_FINISHED,
            status=status,
            reason=_safe_error_code(reason),
            draft_confirmed=draft_confirmed,
        )


def _safe_error_code(raw: str) -> str:
    if SAFE_ERROR_PATTERN.fullmatch(raw) is not None:
        return raw
    return "vcs_error"


def _parse_bounded_json_object(raw: object, max_bytes: int) -> JsonObject | None:
    if raw is None:
        return None
    try:
        payload: object = parse_json(raw) if isinstance(raw, str) else raw
        validated = parse_json_object(payload, max_bytes=max_bytes)
        size = len(canonical_json(validated).encode("utf-8"))
    except (TypeError, ValueError, RecursionError, UnicodeError):
        return None
    if size > max_bytes:
        return None
    return validated


def _read_observation(raw: object) -> PendingHeadObservation | None:
    if raw is None:
        return None
    try:
        payload: object = parse_json(raw) if isinstance(raw, str) else raw
        parsed = PendingHeadObservation.model_validate(payload)
        bounded_observation_document(parsed)
    except (TypeError, ValueError, VcsRefValidationError, RecursionError):
        return None
    return parsed


def _single_identity(
    identities: tuple[ChangeRequestIdentity, ...],
) -> ChangeRequestIdentity | None:
    return identities[0] if len(identities) == 1 else None


def _refused(
    approval_id: str,
    wait_id: str,
    node_id: str,
    run_id: str,
    reason: str,
    *,
    error_class: ErrorClass | None = None,
    bound_commit_sha: str | None = None,
    observed_head_sha: str | None = None,
    identity: ChangeRequestIdentity | None = None,
    fact: ChangeRequestFact | None = None,
    acknowledged_create: bool = False,
    reconciled: bool = False,
) -> DraftChangeRequestOutcome:
    safe_reason = _safe_error_code(reason)
    _emit("refused", safe_reason, False)
    return DraftChangeRequestOutcome(
        status="refused",
        approval_id=approval_id,
        wait_id=wait_id,
        node_id=node_id,
        run_id=run_id,
        bound_commit_sha=bound_commit_sha,
        observed_head_sha=observed_head_sha,
        identity=identity,
        fact=fact,
        error_class=error_class,
        reason=safe_reason,
        acknowledged_create=acknowledged_create,
        reconciled=reconciled,
    )


def _unknown(
    snapshot: _DispatchSnapshot,
    reason: str,
    *,
    observed_head_sha: str | None = None,
    identity: ChangeRequestIdentity | None = None,
    acknowledged_create: bool = False,
) -> DraftChangeRequestOutcome:
    safe_reason = _safe_error_code(reason)
    _emit("unknown", safe_reason, False)
    return DraftChangeRequestOutcome(
        status="unknown",
        approval_id=snapshot.approval_id,
        wait_id=snapshot.wait_id,
        node_id=snapshot.node_id,
        run_id=snapshot.run_id,
        bound_commit_sha=snapshot.bound_commit_sha,
        observed_head_sha=observed_head_sha,
        identity=identity,
        reason=safe_reason,
        acknowledged_create=acknowledged_create,
    )


def _validate_inputs(
    namespace_id: str,
    approval_id: str,
    dispatch: ChangeRequestDispatch,
    precreate_search: ChangeRequestSearch | None,
    precreate_context: ProtocolContext | None,
    recovery_search: ChangeRequestSearch | None,
    recovery_context: ProtocolContext | None,
) -> None:
    if not is_identifier(namespace_id) or not is_identifier(approval_id):
        _emit("refused", "invalid_identifier", False)
        raise DraftChangeRequestInvalid(
            "namespace and approval identifiers must be valid"
        )
    if type(dispatch.draft) is not bool or dispatch.draft is not True:
        _emit("refused", "draft_required", False)
        raise DraftChangeRequestInvalid("post-approval dispatch requires draft=True")
    intent = dispatch.call.intent
    if (precreate_search is None) != (precreate_context is None):
        _emit("refused", "invalid_precreate_config", False)
        raise DraftChangeRequestInvalid(
            "precreate_search and precreate_context must be supplied together"
        )
    if precreate_search is not None and (
        precreate_search.mode != "precreate" or precreate_search.call.intent != intent
    ):
        _emit("refused", "invalid_precreate_config", False)
        raise DraftChangeRequestInvalid(
            "precreate_search must use mode='precreate' and match dispatch intent"
        )
    if (recovery_search is None) != (recovery_context is None):
        _emit("refused", "invalid_recovery_config", False)
        raise DraftChangeRequestInvalid(
            "recovery_search and recovery_context must be supplied together"
        )
    if recovery_search is not None and (
        recovery_search.mode != "historical" or recovery_search.call.intent != intent
    ):
        _emit("refused", "invalid_recovery_config", False)
        raise DraftChangeRequestInvalid(
            "recovery_search must use mode='historical' and match dispatch intent"
        )


async def _load_dispatch_row(
    connection: AsyncConnection,
    namespace_id: str,
    approval_id: str,
    *,
    publisher: bool = False,
) -> _LoadedApproval | None:
    req, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
    observation_text, _ = payload_projection(
        connection, timer.observation, MAX_OBSERVATION_BYTES
    )
    response_text, _ = payload_projection(connection, req.response, MAX_RESPONSE_BYTES)
    approver_text, _ = payload_projection(connection, req.approver, MAX_APPROVER_BYTES)
    statement = (
        select(
            req.id,
            timer.id,
            node.id,
            parent.id,
            req.status,
            timer.status,
            node.status,
            parent.status,
            parent.finished_at,
            parent.deadline_expired_at,
            req.bound_commit_sha,
            req.evaluation_error.is_not(None),
            response_text,
            approver_text,
            observation_text,
        )
        .select_from(
            approval_request.join(wait, req.wait_id == timer.id)
            .join(node_instance, req.node_instance_id == node.id)
            .join(run, node.run_id == parent.id)
        )
        .where(
            parent.namespace_id == namespace_id,
            req.id == approval_id,
            timer.kind == WAIT_KIND_APPROVAL,
            timer.node_instance_id == node.id,
        )
        .limit(1)
    )
    if not publisher:
        statement = statement.where(
            req.form["kind"].as_string().is_distinct_from("publication")
        )
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    revision = None
    if row[4] == APPROVAL_STATUS_APPROVED:
        try:
            record = await read_bound_approval(connection, namespace_id, approval_id)
            if record is not None:
                revision = record.revision
        except (BoundApprovalError, ValidationError):
            revision = None
    return _LoadedApproval(
        approval_id=str(row[0]),
        wait_id=str(row[1]),
        node_id=str(row[2]),
        run_id=str(row[3]),
        approval_status=str(row[4]),
        wait_status=str(row[5]),
        node_status=str(row[6]),
        run_status=str(row[7]),
        run_finished=row[8] is not None,
        run_deadline_expired=row[9] is not None,
        bound_commit_sha=None if row[10] is None else str(row[10]),
        has_evaluation_error=bool(row[11]),
        response=row[12],
        approver=row[13],
        raw_observation=row[14],
        revision=revision,
    )


def _inactive_run_reason(loaded: _LoadedApproval) -> str | None:
    if loaded.run_status != "running":
        if loaded.run_status == "cancelled":
            return "run_cancelled"
        if loaded.run_status == "failed":
            return "run_failed"
        if loaded.run_status == "timed_out":
            return "run_timed_out"
        return "run_not_active"
    if loaded.run_finished or loaded.run_deadline_expired:
        return "run_not_active"
    return None


def _approval_refusal_reason(loaded: _LoadedApproval) -> str | None:
    if loaded.approval_status != APPROVAL_STATUS_APPROVED:
        if loaded.approval_status == APPROVAL_STATUS_PENDING:
            return "approval_not_approved"
        if loaded.approval_status == APPROVAL_STATUS_INVALIDATED:
            return "approval_invalidated"
        if loaded.approval_status == APPROVAL_STATUS_CANCELLED:
            return "approval_cancelled"
        if loaded.approval_status == APPROVAL_STATUS_REJECTED:
            return "approval_rejected"
        if loaded.approval_status == APPROVAL_STATUS_EXPIRED:
            return "approval_expired"
        return "approval_status_invalid"
    if loaded.wait_status != WAIT_STATUS_RESOLVED:
        if loaded.wait_status == WAIT_STATUS_CANCELLED:
            return "wait_cancelled"
        if loaded.wait_status == WAIT_STATUS_EXPIRED:
            return "wait_expired"
        return "wait_not_resolved"
    if loaded.node_status != "succeeded":
        return "node_not_succeeded"
    if loaded.has_evaluation_error:
        return "approval_evaluation_error"
    approver = _parse_bounded_json_object(loaded.approver, MAX_APPROVER_BYTES)
    if approver is None or not approver:
        return "approval_response_invalid"
    response = _parse_bounded_json_object(loaded.response, MAX_RESPONSE_BYTES)
    if (
        response is None
        or response.get("decision") != "approve"
        or type(response.get("version")) is not int
        or response["version"] not in (1, 2)
        or (
            (response["version"] == 2 or "revision" in response)
            and (loaded.revision is None or response.get("revision") != loaded.revision)
        )
    ):
        return "approval_response_invalid"
    return None


@dataclass(frozen=True, slots=True, repr=False)
class ApprovedDraft:
    reviewer: str
    revision: str
    observation: PendingHeadObservation
    active: bool


async def approved_draft(
    connection: AsyncConnection, namespace_id: str, approval_id: str
) -> ApprovedDraft | None:
    loaded = await _load_dispatch_row(
        connection, namespace_id, approval_id, publisher=True
    )
    if loaded is None or _approval_refusal_reason(loaded) is not None:
        return None
    response = _parse_bounded_json_object(loaded.response, MAX_RESPONSE_BYTES)
    actor = _parse_bounded_json_object(loaded.approver, MAX_APPROVER_BYTES)
    observation = _read_observation(loaded.raw_observation)
    if (
        loaded.revision is None
        or response is None
        or response.get("version") != 2
        or actor is None
        or actor.get("kind") != "user"
        or not isinstance(actor.get("owner"), str)
        or observation is None
        or observation.current is None
        or observation.bound_commit_sha != loaded.bound_commit_sha
        or observation.last_observed_head_sha != loaded.bound_commit_sha
    ):
        return None
    reviewer = actor["owner"]
    if not isinstance(reviewer, str) or not reviewer:
        return None
    return ApprovedDraft(
        reviewer, loaded.revision, observation, _inactive_run_reason(loaded) is None
    )


async def _snapshot_approved(
    database: Database,
    namespace_id: str,
    approval_id: str,
    published: VcsRef,
) -> tuple[_DispatchSnapshot | None, DraftChangeRequestOutcome | None]:
    async with database.read_transaction() as reader:
        loaded = await _load_dispatch_row(reader, namespace_id, approval_id)
    if loaded is None:
        _emit("refused", "approval_not_found", False)
        raise DraftChangeRequestConflict("bound approval request was not found")
    if loaded.bound_commit_sha is None:
        _emit("refused", "approval_not_bound", False)
        raise DraftChangeRequestInvalid("approval request is not commit-bound")
    if not is_commit_sha(loaded.bound_commit_sha):
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            "invalid_bound_commit",
            error_class=ErrorClass.ARTIFACT_INVALID,
        )
    observation = _read_observation(loaded.raw_observation)
    previous = observation.draft_action if observation is not None else None
    refusal = _approval_refusal_reason(loaded)
    history_only = (
        previous is not None
        and previous.status == "unknown"
        and previous.create_attempted
    )
    if not history_only:
        refusal = refusal or _inactive_run_reason(loaded)
    if refusal is not None:
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            refusal,
            bound_commit_sha=loaded.bound_commit_sha,
        )
    if observation is None or loaded.revision is None:
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            "observation_invalid",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=loaded.bound_commit_sha,
        )
    if observation.bound_commit_sha != loaded.bound_commit_sha:
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            "observation_commit_mismatch",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=loaded.bound_commit_sha,
        )
    if published.commit != loaded.bound_commit_sha:
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            "dispatch_commit_mismatch",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=loaded.bound_commit_sha,
        )
    target = observation.current
    if (target is None and not history_only) or (
        target is not None and target.ref != published
    ):
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            "dispatch_ref_mismatch",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=loaded.bound_commit_sha,
        )
    if not history_only and (
        len(observation.model_dump_json(exclude={"draft_action"}).encode())
        + DRAFT_ACTION_RESERVE_BYTES
        > MAX_OBSERVATION_BYTES
    ):
        return None, _refused(
            loaded.approval_id,
            loaded.wait_id,
            loaded.node_id,
            loaded.run_id,
            "observation_too_large",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=loaded.bound_commit_sha,
        )
    return (
        _DispatchSnapshot(
            approval_id=loaded.approval_id,
            wait_id=loaded.wait_id,
            node_id=loaded.node_id,
            run_id=loaded.run_id,
            bound_commit_sha=loaded.bound_commit_sha,
            observation=observation,
            revision=loaded.revision,
        ),
        None,
    )


def _validate_fact(
    snapshot: _DispatchSnapshot,
    dispatch: ChangeRequestDispatch,
    fact: ChangeRequestFact,
    identities: tuple[ChangeRequestIdentity, ...],
    *,
    status: Literal["created", "observed"],
    verified_head: str,
    reason: str,
    draft_refusal_reason: str,
    base_refusal_reason: str,
    repo_refusal_reason: str,
    acknowledged_create: bool,
    reconciled: bool,
) -> DraftChangeRequestOutcome:
    intent = dispatch.call.intent
    if identities and fact.identity not in identities:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            "identity_mismatch",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=fact.identity,
            acknowledged_create=acknowledged_create,
            reconciled=reconciled,
        )
    if fact.state != "open":
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            "change_request_not_open",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=fact.identity,
            acknowledged_create=acknowledged_create,
            reconciled=reconciled,
        )
    if type(fact.draft) is not bool or fact.draft is not True:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            draft_refusal_reason,
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=fact.identity,
            acknowledged_create=acknowledged_create,
            reconciled=reconciled,
        )
    if fact.head != snapshot.bound_commit_sha:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            CANDIDATE_MOVED_CODE,
            error_class=ErrorClass.CANDIDATE_MOVED,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=fact.head,
            identity=fact.identity,
            acknowledged_create=acknowledged_create,
            reconciled=reconciled,
        )
    if fact.base != intent.published.base_commit:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            base_refusal_reason,
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=fact.identity,
            acknowledged_create=acknowledged_create,
            reconciled=reconciled,
        )
    if fact.identity.repository_id != intent.repository_id:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            repo_refusal_reason,
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=fact.identity,
            acknowledged_create=acknowledged_create,
            reconciled=reconciled,
        )
    _emit(status, reason, True)
    return DraftChangeRequestOutcome(
        status=status,
        approval_id=snapshot.approval_id,
        wait_id=snapshot.wait_id,
        node_id=snapshot.node_id,
        run_id=snapshot.run_id,
        bound_commit_sha=snapshot.bound_commit_sha,
        observed_head_sha=verified_head,
        identity=fact.identity,
        fact=fact,
        reason=reason,
        acknowledged_create=acknowledged_create,
        reconciled=reconciled,
    )


async def _reconcile_after_unknown(
    snapshot: _DispatchSnapshot,
    change_requests: VcsChangeRequests,
    dispatch: ChangeRequestDispatch,
    recovery_search: ChangeRequestSearch | None,
    recovery_context: ProtocolContext | None,
    verified_head: str,
    initial_reason: str,
    acknowledged_create: bool,
) -> DraftChangeRequestOutcome:
    if recovery_search is None or recovery_context is None:
        return _unknown(
            snapshot,
            initial_reason,
            observed_head_sha=verified_head,
            acknowledged_create=acknowledged_create,
        )
    try:
        recovered = await change_requests.lookup_change_request(
            recovery_search, recovery_context
        )
    except asyncio.CancelledError:
        _emit("unknown", "cancelled_during_reconcile", False)
        raise
    except TimeoutError:
        return _unknown(
            snapshot,
            initial_reason,
            observed_head_sha=verified_head,
            acknowledged_create=acknowledged_create,
        )
    except KoraProtocolError:
        return _unknown(
            snapshot,
            initial_reason,
            observed_head_sha=verified_head,
            acknowledged_create=acknowledged_create,
        )
    if recovered.outcome == "observed" and recovered.fact is not None:
        return _validate_fact(
            snapshot,
            dispatch,
            recovered.fact,
            recovered.identities,
            status="observed",
            verified_head=verified_head,
            reason="reconciled_after_unknown",
            draft_refusal_reason="draft_not_confirmed",
            base_refusal_reason="reconciled_base_mismatch",
            repo_refusal_reason="reconciled_repository_mismatch",
            acknowledged_create=acknowledged_create,
            reconciled=True,
        )
    if recovered.outcome == "conflict":
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            "reconcile_conflict",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=_single_identity(recovered.identities),
            acknowledged_create=acknowledged_create,
            reconciled=True,
        )
    return _unknown(
        snapshot,
        initial_reason,
        observed_head_sha=verified_head,
        identity=_single_identity(recovered.identities),
        acknowledged_create=acknowledged_create,
    )


def _handle_precreate_result(
    snapshot: _DispatchSnapshot,
    dispatch: ChangeRequestDispatch,
    precreate: ChangeRequestResult,
    verified_head: str,
) -> DraftChangeRequestOutcome | None:
    if precreate.outcome == "absent":
        return None
    if precreate.outcome == "observed" and precreate.fact is not None:
        return _validate_fact(
            snapshot,
            dispatch,
            precreate.fact,
            precreate.identities,
            status="observed",
            verified_head=verified_head,
            reason="preexisting_draft",
            draft_refusal_reason="preexisting_not_draft",
            base_refusal_reason="preexisting_base_mismatch",
            repo_refusal_reason="preexisting_repository_mismatch",
            acknowledged_create=False,
            reconciled=True,
        )
    if precreate.outcome == "conflict":
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            "precreate_conflict",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=_single_identity(precreate.identities),
        )
    return _unknown(
        snapshot,
        "precreate_unresolved",
        observed_head_sha=verified_head,
        identity=_single_identity(precreate.identities),
    )


def _intent_digest(dispatch: ChangeRequestDispatch) -> str:
    intent = dispatch.call.intent
    document: JsonObject = {
        "binding": intent.binding,
        "revision": intent.binding_revision,
        "repository_id": intent.repository_id,
        "base_branch": intent.base_branch,
        "published": intent.published.model_dump(mode="json"),
    }
    return sha256(canonical_json(document).encode()).hexdigest()


def _action_observation(
    snapshot: _DispatchSnapshot,
    digest: str,
    outcome: DraftChangeRequestOutcome,
    at: datetime,
    *,
    attempted: bool,
    in_progress: bool = False,
) -> DraftActionObservation:
    if outcome.reason == GRANT_REFUSAL:
        reason = GRANT_REFUSAL_REASON
    else:
        try:
            reason = ACTION_REASON.validate_python(outcome.reason)
        except ValidationError:
            reason = "vcs_error"
    fact = outcome.fact
    identity = fact.identity if fact is not None else None
    number = identity.number if identity is not None else None
    return DraftActionObservation(
        approval_id=snapshot.approval_id,
        bound_commit_sha=snapshot.bound_commit_sha,
        intent_digest=digest,
        create_attempted=attempted,
        create_in_progress=in_progress,
        acknowledged_create=outcome.acknowledged_create,
        status="reconciled"
        if outcome.status == "observed" and reason == "reconciled_after_unknown"
        else outcome.status,
        observed_head_sha=outcome.observed_head_sha
        if is_commit_sha(outcome.observed_head_sha)
        else None,
        external_id=identity.repository_id if identity is not None else None,
        number=number,
        url=safe_draft_url(fact.url, number) if fact is not None else None,
        reason=reason,
        error_class=outcome.error_class,
        observed_at=at,
    )


def _local_grant_refusal(action: DraftActionObservation) -> bool:
    return (
        action.status == "refused"
        and action.reason == GRANT_REFUSAL_REASON
        and action.error_class == ErrorClass.CONFIG_ERROR
        and not action.create_attempted
        and action.observed_head_sha == action.bound_commit_sha
        and action.external_id is None
        and action.number is None
    )


async def _save_action(
    database: Database,
    namespace_id: str,
    snapshot: _DispatchSnapshot,
    action: DraftActionObservation,
) -> _DispatchSnapshot:
    async with database.transaction() as writer:
        await writer.execute(select(1))
        if (
            writer.dialect.name == POSTGRESQL
            and not await writable_postgres_transaction(writer)
        ):
            raise DraftChangeRequestConflict("dispatch requires a writable transaction")
        await TransitionLocks(writer).acquire_run(snapshot.run_id)
        loaded = await _load_dispatch_row(writer, namespace_id, snapshot.approval_id)
        if (
            loaded is None
            or loaded.run_id != snapshot.run_id
            or loaded.wait_id != snapshot.wait_id
            or loaded.node_id != snapshot.node_id
            or loaded.revision != snapshot.revision
            or loaded.bound_commit_sha != snapshot.bound_commit_sha
            or _approval_refusal_reason(loaded) is not None
            or _read_observation(loaded.raw_observation) != snapshot.observation
            or (action.create_in_progress and _inactive_run_reason(loaded) is not None)
        ):
            raise DraftChangeRequestConflict("approval changed during draft dispatch")
        updated = PendingHeadObservation.model_validate(
            {**snapshot.observation.model_dump(mode="json"), "draft_action": action}
        )
        saved = await writer.scalar(
            update(wait)
            .where(
                wait.c.id == snapshot.wait_id,
                wait.c.node_instance_id == snapshot.node_id,
                wait.c.status == WAIT_STATUS_RESOLVED,
            )
            .values(
                observation=bounded_observation_document(updated),
                updated_at=action.observed_at,
            )
            .returning(wait.c.id)
        )
        if saved != snapshot.wait_id:
            raise DraftChangeRequestConflict("draft observation was not recorded")
    return replace(snapshot, observation=updated)


async def dispatch_draft_change_request(
    database: Database,
    namespace_id: str,
    approval_id: str,
    vcs: HeadReader,
    change_requests: VcsChangeRequests,
    dispatch: ChangeRequestDispatch,
    vcs_context: ProtocolContext,
    create_context: ProtocolContext,
    *,
    precreate_search: ChangeRequestSearch | None = None,
    precreate_context: ProtocolContext | None = None,
    recovery_search: ChangeRequestSearch | None = None,
    recovery_context: ProtocolContext | None = None,
) -> DraftChangeRequestOutcome:
    """Verify a bound approval and its live head before opening a draft PR."""
    _validate_inputs(
        namespace_id,
        approval_id,
        dispatch,
        precreate_search,
        precreate_context,
        recovery_search,
        recovery_context,
    )
    snapshot, early = await _snapshot_approved(
        database,
        namespace_id,
        approval_id,
        dispatch.call.intent.published,
    )
    if early is not None:
        return early
    if snapshot is None:
        _emit("refused", "approval_snapshot_unavailable", False)
        raise DraftChangeRequestConflict("approved snapshot was unavailable")
    digest = _intent_digest(dispatch)
    previous = snapshot.observation.draft_action
    if previous is not None:
        if previous.approval_id != approval_id or previous.intent_digest != digest:
            raise DraftChangeRequestConflict("draft dispatch identity changed")
        if previous.status != "unknown" and not _local_grant_refusal(previous):
            raise DraftChangeRequestConflict("draft dispatch is already settled")
        if previous.create_in_progress:
            return _unknown(
                snapshot, previous.reason, observed_head_sha=previous.observed_head_sha
            )
        if previous.create_attempted:
            recovered = await _reconcile_after_unknown(
                snapshot,
                change_requests,
                dispatch,
                recovery_search,
                recovery_context,
                snapshot.bound_commit_sha,
                previous.reason,
                previous.acknowledged_create,
            )
            if recovered.status != "unknown":
                await _save_action(
                    database,
                    namespace_id,
                    snapshot,
                    _action_observation(
                        snapshot,
                        digest,
                        recovered,
                        vcs_context.clock.now(),
                        attempted=True,
                    ),
                )
            return recovered
    outcome = await _check_before_create(
        snapshot,
        vcs,
        change_requests,
        dispatch,
        vcs_context,
        precreate_search,
        precreate_context,
    )
    if outcome is not None:
        await _save_action(
            database,
            namespace_id,
            snapshot,
            _action_observation(
                snapshot, digest, outcome, vcs_context.clock.now(), attempted=False
            ),
        )
        return outcome
    marker = DraftChangeRequestOutcome(
        status="unknown",
        approval_id=snapshot.approval_id,
        wait_id=snapshot.wait_id,
        node_id=snapshot.node_id,
        run_id=snapshot.run_id,
        bound_commit_sha=snapshot.bound_commit_sha,
        observed_head_sha=snapshot.bound_commit_sha,
        reason="create_outcome_unknown",
    )
    pending = _action_observation(
        snapshot,
        digest,
        marker,
        vcs_context.clock.now(),
        attempted=True,
        in_progress=True,
    )
    released = DraftActionObservation.model_validate(
        {**pending.model_dump(), "create_in_progress": False}
    )

    async def release_marker(owned: _DispatchSnapshot) -> None:
        await _save_action(database, namespace_id, owned, released)

    snapshot = await finish_releasing(
        _save_action(database, namespace_id, snapshot, pending), release_marker
    )
    final = released
    try:
        result = await _create_verified(
            snapshot,
            change_requests,
            dispatch,
            create_context,
            recovery_search,
            recovery_context,
        )
        final = _action_observation(
            snapshot,
            digest,
            result,
            vcs_context.clock.now(),
            attempted=result.reason != GRANT_REFUSAL,
        )
    finally:
        await complete(_save_action(database, namespace_id, snapshot, final))
    return result


async def _check_before_create(
    snapshot: _DispatchSnapshot,
    vcs: HeadReader,
    change_requests: VcsChangeRequests,
    dispatch: ChangeRequestDispatch,
    vcs_context: ProtocolContext,
    precreate_search: ChangeRequestSearch | None,
    precreate_context: ProtocolContext | None,
) -> DraftChangeRequestOutcome | None:
    target = snapshot.observation.current
    if target is None:
        raise DraftChangeRequestConflict("missing approved target")
    try:
        verified_head = await verify_approved_head(
            vcs,
            target.ref,
            snapshot.bound_commit_sha,
            vcs_context,
        )
    except asyncio.CancelledError:
        _emit("refused", "cancelled_before_dispatch", False)
        raise
    except ApprovedHeadInvalid as invalid:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            invalid.reason,
            error_class=invalid.error_class,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=invalid.observed_head_sha,
        )
    except BoundApprovalInvalid:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            "invalid_bound_commit",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
        )
    except TimeoutError:
        return _unknown(snapshot, "head_check_timeout")
    except KoraProtocolError:
        return _unknown(snapshot, "precreate_unresolved")
    if verified_head != snapshot.bound_commit_sha:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            CANDIDATE_MOVED_CODE,
            error_class=ErrorClass.CANDIDATE_MOVED,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
        )
    if precreate_search is not None and precreate_context is not None:
        try:
            precreate = await change_requests.lookup_change_request(
                precreate_search, precreate_context
            )
        except asyncio.CancelledError:
            _emit("refused", "cancelled_before_dispatch", False)
            raise
        except TimeoutError:
            return _unknown(
                snapshot, "precreate_timeout", observed_head_sha=verified_head
            )
        except KoraProtocolError:
            return _unknown(
                snapshot, "precreate_unresolved", observed_head_sha=verified_head
            )
        precreate_outcome = _handle_precreate_result(
            snapshot, dispatch, precreate, verified_head
        )
        if precreate_outcome is not None:
            return precreate_outcome
    return None


async def _create_verified(
    snapshot: _DispatchSnapshot,
    change_requests: VcsChangeRequests,
    dispatch: ChangeRequestDispatch,
    create_context: ProtocolContext,
    recovery_search: ChangeRequestSearch | None,
    recovery_context: ProtocolContext | None,
) -> DraftChangeRequestOutcome:
    verified_head = snapshot.bound_commit_sha
    try:
        created = await change_requests.create_change_request(dispatch, create_context)
    except ChangeRequestGrantRejected:
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            GRANT_REFUSAL,
            error_class=ErrorClass.CONFIG_ERROR,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
        )
    except asyncio.CancelledError:
        _emit("unknown", "cancelled_during_dispatch", False)
        raise
    except TimeoutError:
        return await _reconcile_after_unknown(
            snapshot,
            change_requests,
            dispatch,
            recovery_search,
            recovery_context,
            verified_head,
            "create_timeout",
            False,
        )
    except KoraProtocolError as error:
        return await _reconcile_after_unknown(
            snapshot,
            change_requests,
            dispatch,
            recovery_search,
            recovery_context,
            verified_head,
            "vcs_remote_unreachable"
            if error.code == "vcs_remote_unreachable"
            else "vcs_error",
            False,
        )
    if created.outcome == "created":
        if created.fact is None:
            return _refused(
                snapshot.approval_id,
                snapshot.wait_id,
                snapshot.node_id,
                snapshot.run_id,
                "draft_not_confirmed",
                error_class=ErrorClass.ARTIFACT_INVALID,
                bound_commit_sha=snapshot.bound_commit_sha,
                observed_head_sha=verified_head,
                identity=_single_identity(created.identities),
                acknowledged_create=created.acknowledged_create,
            )
        if not created.acknowledged_create:
            return _refused(
                snapshot.approval_id,
                snapshot.wait_id,
                snapshot.node_id,
                snapshot.run_id,
                "create_not_acknowledged",
                error_class=ErrorClass.ARTIFACT_INVALID,
                bound_commit_sha=snapshot.bound_commit_sha,
                observed_head_sha=verified_head,
                identity=created.fact.identity,
                acknowledged_create=False,
            )
        return _validate_fact(
            snapshot,
            dispatch,
            created.fact,
            created.identities,
            status="created",
            verified_head=verified_head,
            reason="draft_created",
            draft_refusal_reason="draft_not_confirmed",
            base_refusal_reason="created_base_mismatch",
            repo_refusal_reason="created_repository_mismatch",
            acknowledged_create=True,
            reconciled=False,
        )
    if created.outcome == "observed" and created.fact is not None:
        return _validate_fact(
            snapshot,
            dispatch,
            created.fact,
            created.identities,
            status="observed",
            verified_head=verified_head,
            reason="draft_observed",
            draft_refusal_reason="draft_not_confirmed",
            base_refusal_reason="observed_base_mismatch",
            repo_refusal_reason="observed_repository_mismatch",
            acknowledged_create=created.acknowledged_create,
            reconciled=True,
        )
    if created.outcome == "conflict":
        return _refused(
            snapshot.approval_id,
            snapshot.wait_id,
            snapshot.node_id,
            snapshot.run_id,
            "create_conflict",
            error_class=ErrorClass.ARTIFACT_INVALID,
            bound_commit_sha=snapshot.bound_commit_sha,
            observed_head_sha=verified_head,
            identity=_single_identity(created.identities),
            acknowledged_create=created.acknowledged_create,
        )
    return await _reconcile_after_unknown(
        snapshot,
        change_requests,
        dispatch,
        recovery_search,
        recovery_context,
        verified_head,
        "create_outcome_unknown",
        created.acknowledged_create,
    )
