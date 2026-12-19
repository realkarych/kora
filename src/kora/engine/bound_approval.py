import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Final, Literal, Protocol, Self, TypeGuard, cast

from pydantic import Field, StrictInt, StrictStr, ValidationError, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database
from kora.db.cost_reads import payload_projection
from kora.db.identifiers import Clock, IdentifierGenerator, is_identifier
from kora.db.tables import (
    FINISHED_NODE_STATUSES,
    approval_request,
    artifact_version,
    event,
    node_instance,
    run,
    wait,
)
from kora.db.transactions import WriterTransactionError
from kora.db.types import (
    POSTGRESQL,
    JsonObject,
    canonical_json,
    normalise_timestamp,
    parse_json,
)
from kora.engine.approval_cost import calculate_approval_cost
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.writer_mode import writable_postgres_transaction
from kora.ir.json import JsonObjectField, parse_json_object
from kora.ir.node import ErrorClass
from kora.ir.scalars import NodeId
from kora.ir.vcs_ref import VcsRef
from kora.protocols.boundary import BoundaryModel
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import Identifier, Instant, Sha256

OBJECT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
)
ERROR_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{0,63}$"
GATE_KEY_PATTERN: Final[str] = r"^[a-z][a-z0-9_.:-]{0,63}$"
CHANNEL_PATTERN: Final[str] = r"^[a-z][a-z0-9_.-]{0,63}$"

MAX_GATE_DIGESTS: Final[int] = 32
MAX_BOUND_DIGESTS_BYTES: Final[int] = 4_096
MAX_FORM_BYTES: Final[int] = 16_384
MAX_OBSERVATION_BYTES: Final[int] = 65_536
MAX_BACKOFF_FAILURES: Final[int] = 1_000_000
BASE_BACKOFF_SECONDS: Final[int] = 5
MAX_BACKOFF_SECONDS: Final[int] = 300
MAX_BACKOFF_EXPONENT: Final[int] = 16

WAIT_KIND_APPROVAL: Final[str] = "approval"
WAIT_STATUS_OPEN: Final[str] = "open"
WAIT_STATUS_CANCELLED: Final[str] = "cancelled"
APPROVAL_STATUS_PENDING: Final[str] = "pending"
APPROVAL_STATUS_INVALIDATED: Final[str] = "invalidated"
PENDING_HEAD_KIND: Final[str] = "pending_head"
MISSING_REF_CODE: Final[str] = "vcs_ref_missing"
UNREACHABLE_CODE: Final[str] = "vcs_remote_unreachable"
CANDIDATE_MOVED_CODE: Final[str] = "candidate_moved"
INVALID_HEAD_CODE: Final[str] = "invalid_head_sha"

CommitSha = Annotated[StrictStr, Field(pattern=OBJECT_ID_PATTERN.pattern)]
GateKey = Annotated[StrictStr, Field(pattern=GATE_KEY_PATTERN)]
ChannelName = Annotated[StrictStr, Field(pattern=CHANNEL_PATTERN)]
ErrorCode = Annotated[StrictStr, Field(pattern=ERROR_CODE_PATTERN)]


class BoundApprovalError(ValueError):
    pass


class BoundApprovalInvalid(BoundApprovalError):
    pass


class BoundApprovalConflict(BoundApprovalError):
    pass


class ApprovedHeadInvalid(BoundApprovalError):
    def __init__(
        self,
        error_class: ErrorClass,
        reason: str,
        observed_head_sha: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.error_class = error_class
        self.reason = reason
        self.observed_head_sha = observed_head_sha


class HeadReader(Protocol):
    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str: ...


class PendingHeadTarget(BoundaryModel):
    kind: Literal["pending_head"] = PENDING_HEAD_KIND
    ref: VcsRef
    bound_commit_sha: CommitSha
    gate_digests: dict[GateKey, Sha256]

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if self.ref.commit != self.bound_commit_sha:
            raise ValueError("target ref commit must match bound_commit_sha")
        _check_gate_digests_bounds(self.gate_digests)
        return self


class ObservationBackoff(BoundaryModel):
    failures: Annotated[StrictInt, Field(ge=0, le=MAX_BACKOFF_FAILURES)] = 0
    next_attempt_at: Instant | None = None
    last_error_code: ErrorCode | None = None


class PendingHeadObservation(BoundaryModel):
    version: Literal[1] = 1
    current: PendingHeadTarget | None = None
    bound_commit_sha: CommitSha
    gate_digests: dict[GateKey, Sha256]
    last_observed_at: Instant | None = None
    last_observed_head_sha: CommitSha | None = None
    backoff: ObservationBackoff = Field(default_factory=ObservationBackoff)

    @model_validator(mode="after")
    def validate_consistency(self) -> Self:
        _check_gate_digests_bounds(self.gate_digests)
        if self.current is not None and (
            self.current.bound_commit_sha != self.bound_commit_sha
            or self.current.gate_digests != self.gate_digests
        ):
            raise ValueError("current target must match bound observation state")
        return self


class BoundApprovalSpec(BoundaryModel):
    node_id: Identifier
    node_path: NodeId
    context_artifact_version_id: Identifier
    bound_commit_sha: CommitSha
    gate_digests: dict[GateKey, Sha256]
    target_ref: VcsRef
    form: JsonObjectField
    channel: ChannelName = "inbox"
    wake_at: Instant | None = None

    @model_validator(mode="after")
    def validate_spec(self) -> Self:
        if self.target_ref.commit != self.bound_commit_sha:
            raise ValueError("target_ref commit must match bound_commit_sha")
        _check_gate_digests_bounds(self.gate_digests)
        return self


@dataclass(frozen=True, slots=True)
class OpenedBoundApproval:
    approval_id: str
    wait_id: str
    node_id: str
    bound_commit_sha: str
    wake_at: datetime | None
    observation: PendingHeadObservation


PendingHeadStatus = Literal[
    "unchanged", "invalidated", "retry_backoff", "backoff_active", "noop", "contended"
]


@dataclass(frozen=True, slots=True)
class PendingHeadOutcome:
    status: PendingHeadStatus
    approval_id: str
    wait_id: str
    approval_status: str
    node_status: str
    observed_head_sha: str | None = None
    error_class: ErrorClass | None = None
    reason: str | None = None
    backoff_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class _PendingSnapshot:
    scope: GraphResourceScope
    run_id: str
    node_id: str
    node_path: str
    wait_id: str
    approval_id: str
    bound_commit_sha: str
    target_ref: VcsRef


def is_commit_sha(value: object) -> TypeGuard[str]:
    return type(value) is str and OBJECT_ID_PATTERN.fullmatch(value) is not None


def _check_gate_digests_bounds(digests: dict[str, str]) -> None:
    if len(digests) > MAX_GATE_DIGESTS:
        raise ValueError("gate_digests exceeds maximum entries")
    encoded = canonical_json(dict(sorted(digests.items()))).encode("utf-8")
    if len(encoded) > MAX_BOUND_DIGESTS_BYTES:
        raise ValueError("gate_digests exceeds maximum byte size")


def _sorted_gate_digests(digests: dict[str, str]) -> dict[str, str]:
    return dict(sorted(digests.items()))


def _canonical_json_size(value: JsonObject) -> int:
    return len(canonical_json(value).encode("utf-8"))


def _bounded_observation_document(observation: PendingHeadObservation) -> JsonObject:
    document = cast(JsonObject, observation.model_dump(mode="json"))
    if _canonical_json_size(document) > MAX_OBSERVATION_BYTES:
        raise BoundApprovalInvalid("pending_head observation exceeds maximum byte size")
    return document


def _bounded_form_document(form: JsonObject) -> JsonObject:
    try:
        validated = parse_json_object(form, max_bytes=MAX_FORM_BYTES)
        size = _canonical_json_size(validated)
    except ValueError:
        raise BoundApprovalInvalid("bound approval form is invalid") from None
    if size > MAX_FORM_BYTES:
        raise BoundApprovalInvalid("bound approval form exceeds maximum byte size")
    return validated


def _parse_observation(raw: object) -> PendingHeadObservation:
    if raw is None:
        raise BoundApprovalInvalid("pending_head observation is missing or oversized")
    try:
        payload: object = parse_json(raw) if isinstance(raw, str) else raw
        parsed = PendingHeadObservation.model_validate(payload)
        _bounded_observation_document(parsed)
        return parsed
    except (ValidationError, ValueError):
        raise BoundApprovalInvalid("pending_head observation is invalid") from None


def _backoff_delay(failures: int) -> timedelta:
    exponent = min(max(failures - 1, 0), MAX_BACKOFF_EXPONENT)
    return timedelta(
        seconds=min(BASE_BACKOFF_SECONDS * (2**exponent), MAX_BACKOFF_SECONDS)
    )


def _closed_delivery(current: object, approval_id: str) -> JsonObject:
    revision = 1
    if isinstance(current, dict):
        raw_revision = cast(dict[object, object], current).get("revision")
        if type(raw_revision) is int and raw_revision >= 1:
            revision = raw_revision
    return {
        "version": 1,
        "marker": approval_id,
        "desired_state": "closed",
        "revision": revision + 1,
    }


def _open_delivery(approval_id: str) -> JsonObject:
    return {
        "version": 1,
        "marker": approval_id,
        "desired_state": "open",
        "revision": 1,
    }


def _error_document(error_class: ErrorClass, reason: str) -> JsonObject:
    return {"error_class": error_class.value, "reason": reason}


def _wait_reason(error_class: ErrorClass, code: str) -> JsonObject:
    return {"error_class": error_class.value, "code": code}


async def _require_writer_scope(context: ExpiryContext) -> None:
    try:
        context.locks.require_connection(context.connection)
        context.locks.require(context.run_id)
    except (LockError, WriterTransactionError):
        raise BoundApprovalConflict(
            "bound approval requires an active run writer lock"
        ) from None
    if not is_identifier(context.run_id):
        raise BoundApprovalInvalid("run identifier is invalid")
    if context.connection.dialect.name == POSTGRESQL and not (
        await writable_postgres_transaction(context.connection)
    ):
        raise BoundApprovalConflict(
            "bound approval requires a writable PostgreSQL transaction"
        )
    owner = await context.connection.scalar(
        select(run.c.id).where(
            run.c.id == context.run_id,
            run.c.namespace_id == context.scope.namespace_id,
            run.c.graph_id == context.scope.graph_id,
            run.c.graph_version_id == context.scope.version_id,
            run.c.status == "running",
            run.c.finished_at.is_(None),
            run.c.deadline_expired_at.is_(None),
        )
    )
    if owner is None:
        raise BoundApprovalConflict("run is not active for the provided scope")


def _build_initial_observation(spec: BoundApprovalSpec) -> PendingHeadObservation:
    sorted_digests = _sorted_gate_digests(spec.gate_digests)
    target = PendingHeadTarget(
        ref=spec.target_ref,
        bound_commit_sha=spec.bound_commit_sha,
        gate_digests=sorted_digests,
    )
    return PendingHeadObservation(
        current=target,
        bound_commit_sha=spec.bound_commit_sha,
        gate_digests=sorted_digests,
    )


async def open_bound_approval(
    context: ExpiryContext,
    spec: BoundApprovalSpec,
) -> OpenedBoundApproval:
    await _require_writer_scope(context)
    connection = context.connection
    form = _bounded_form_document(spec.form)
    observation = _build_initial_observation(spec)
    observation_doc = _bounded_observation_document(observation)
    sorted_digests = cast(JsonObject, _sorted_gate_digests(spec.gate_digests))
    wake_at = None if spec.wake_at is None else normalise_timestamp(spec.wake_at)
    node_row = (
        await connection.execute(
            select(
                node_instance.c.id,
                node_instance.c.node_path,
                node_instance.c.status,
                node_instance.c.consumed_versions,
            ).where(
                node_instance.c.id == spec.node_id,
                node_instance.c.run_id == context.run_id,
            )
        )
    ).one_or_none()
    if node_row is None or node_row.node_path != spec.node_path:
        raise BoundApprovalConflict("target node does not exist in run")
    if node_row.status in FINISHED_NODE_STATUSES or node_row.status == "waiting":
        raise BoundApprovalConflict("target node cannot open a bound approval")
    artifact_owner = await connection.scalar(
        select(artifact_version.c.id).where(
            artifact_version.c.id == spec.context_artifact_version_id,
            artifact_version.c.run_id == context.run_id,
        )
    )
    if artifact_owner is None:
        raise BoundApprovalConflict("context artifact version does not exist in run")
    existing_wait = await connection.scalar(
        select(wait.c.id).where(wait.c.node_instance_id == spec.node_id).limit(1)
    )
    existing_request = await connection.scalar(
        select(approval_request.c.id)
        .where(approval_request.c.node_instance_id == spec.node_id)
        .limit(1)
    )
    if existing_wait is not None or existing_request is not None:
        raise BoundApprovalConflict("node already has a wait or approval request")
    now = normalise_timestamp(context.clock())
    cost = await calculate_approval_cost(
        connection,
        context.locks,
        context.scope.namespace_id,
        context.run_id,
        now,
    )
    approval_id = context.identifiers.new()
    wait_id = context.identifiers.new()
    stamps = {"created_at": now, "updated_at": now}
    await connection.execute(
        insert(wait).values(
            id=wait_id,
            node_instance_id=spec.node_id,
            attempt_id=None,
            kind=WAIT_KIND_APPROVAL,
            wake_at=wake_at,
            subscription=None,
            reason=None,
            status=WAIT_STATUS_OPEN,
            observation=observation_doc,
            evaluation_error=None,
            **stamps,
        )
    )
    await connection.execute(
        insert(approval_request).values(
            id=approval_id,
            node_instance_id=spec.node_id,
            wait_id=wait_id,
            channel=spec.channel,
            channel_request_id=None,
            delivery=_open_delivery(approval_id),
            form=form,
            context_artifact_version_id=spec.context_artifact_version_id,
            bound_commit_sha=spec.bound_commit_sha,
            bound_digests=sorted_digests,
            observed_head_sha=None,
            run_cost_version=1,
            run_cost=cast(JsonObject, cost.model_dump(mode="json")),
            status=APPROVAL_STATUS_PENDING,
            response=None,
            approver=None,
            evaluation_error=None,
            **stamps,
        )
    )
    consumed: JsonObject = {}
    existing_consumed: object = node_row.consumed_versions
    if isinstance(existing_consumed, dict):
        consumed.update(cast(JsonObject, existing_consumed))
    consumed["context"] = spec.context_artifact_version_id
    await connection.execute(
        update(node_instance)
        .where(node_instance.c.id == spec.node_id)
        .values(status="waiting", consumed_versions=consumed, updated_at=now)
    )
    await context.event(
        "node.waiting",
        {"node_path": spec.node_path, "reason": "approval"},
        now,
        spec.node_id,
    )
    await context.event(
        "approval.requested",
        {
            "approval_id": approval_id,
            "wait_id": wait_id,
            "bound_commit_sha": spec.bound_commit_sha,
        },
        now,
        spec.node_id,
    )
    return OpenedBoundApproval(
        approval_id=approval_id,
        wait_id=wait_id,
        node_id=spec.node_id,
        bound_commit_sha=spec.bound_commit_sha,
        wake_at=wake_at,
        observation=observation,
    )


async def _load_bound_row(
    connection: AsyncConnection,
    namespace_id: str,
    approval_id: str,
) -> (
    tuple[
        str,
        str,
        str,
        str,
        str,
        str,
        str,
        str,
        str,
        str,
        str | None,
        object,
        object,
        object,
    ]
    | None
):
    req, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
    observation_text, _ = payload_projection(
        connection, timer.observation, MAX_OBSERVATION_BYTES
    )
    statement = (
        select(
            req.id,
            timer.id,
            node.id,
            node.node_path,
            parent.id,
            parent.graph_id,
            parent.graph_version_id,
            req.status,
            timer.status,
            node.status,
            req.bound_commit_sha,
            req.delivery,
            observation_text,
            parent.status,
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
        )
        .limit(1)
    )
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    return (
        str(row[0]),
        str(row[1]),
        str(row[2]),
        str(row[3]),
        str(row[4]),
        str(row[5]),
        str(row[6]),
        str(row[7]),
        str(row[8]),
        str(row[9]),
        None if row[10] is None else str(row[10]),
        row[11],
        row[12],
        row[13],
    )


def _noop(
    approval_id: str,
    wait_id: str,
    approval_status: str,
    node_status: str,
    observed_head_sha: str | None = None,
) -> PendingHeadOutcome:
    return PendingHeadOutcome(
        status="noop",
        approval_id=approval_id,
        wait_id=wait_id,
        approval_status=approval_status,
        node_status=node_status,
        observed_head_sha=observed_head_sha,
    )


def check_bound_head(
    bound_commit_sha: str,
    observed_head_sha: str | None,
    *,
    error_code: str | None = None,
) -> str:
    if not is_commit_sha(bound_commit_sha):
        raise BoundApprovalInvalid("bound_commit_sha must be a 40 or 64 hex SHA")
    if error_code == MISSING_REF_CODE or (
        error_code is None and observed_head_sha is None
    ):
        raise ApprovedHeadInvalid(ErrorClass.ARTIFACT_INVALID, MISSING_REF_CODE)
    if error_code == UNREACHABLE_CODE:
        raise KoraProtocolError(
            UNREACHABLE_CODE, "the remote repository is unreachable", True, {}
        )
    if error_code is not None:
        raise BoundApprovalInvalid("unexpected VCS error code")
    if observed_head_sha is None or not is_commit_sha(observed_head_sha):
        raise ApprovedHeadInvalid(ErrorClass.ARTIFACT_INVALID, INVALID_HEAD_CODE)
    if observed_head_sha != bound_commit_sha:
        raise ApprovedHeadInvalid(
            ErrorClass.CANDIDATE_MOVED,
            CANDIDATE_MOVED_CODE,
            observed_head_sha=observed_head_sha,
        )
    return observed_head_sha


async def verify_approved_head(
    vcs: HeadReader,
    ref: VcsRef,
    bound_commit_sha: str,
    ctx: ProtocolContext,
) -> str:
    if not is_commit_sha(bound_commit_sha) or ref.commit != bound_commit_sha:
        raise BoundApprovalInvalid("target ref commit must match bound_commit_sha")
    try:
        observed = await vcs.head_sha(ref, ctx)
    except KoraProtocolError as error:
        if error.code == MISSING_REF_CODE:
            return check_bound_head(bound_commit_sha, None, error_code=MISSING_REF_CODE)
        raise
    return check_bound_head(bound_commit_sha, observed)


async def _snapshot_pending_head(
    database: Database,
    namespace_id: str,
    approval_id: str,
    clock: Clock,
) -> tuple[_PendingSnapshot | None, PendingHeadOutcome | None]:
    async with database.read_transaction() as reader:
        loaded = await _load_bound_row(reader, namespace_id, approval_id)
        if loaded is None:
            raise BoundApprovalConflict("bound approval request was not found")
        (
            req_id,
            wait_id,
            node_id,
            node_path,
            run_id,
            graph_id,
            version_id,
            req_status,
            wait_status,
            node_status,
            bound_sha,
            _,
            raw_observation,
            run_status,
        ) = loaded
        if bound_sha is None:
            raise BoundApprovalInvalid("approval request is not commit-bound")
        if (
            req_status != APPROVAL_STATUS_PENDING
            or wait_status != WAIT_STATUS_OPEN
            or node_status != "waiting"
            or run_status != "running"
        ):
            return None, _noop(req_id, wait_id, req_status, node_status)
        observation = _parse_observation(raw_observation)
        if observation.bound_commit_sha != bound_sha:
            raise BoundApprovalConflict(
                "observation bound_commit_sha does not match approval request"
            )
        if observation.current is None:
            return None, _noop(
                req_id,
                wait_id,
                req_status,
                node_status,
                observation.last_observed_head_sha,
            )
        now = normalise_timestamp(clock())
        next_attempt = observation.backoff.next_attempt_at
        if next_attempt is not None and now < normalise_timestamp(next_attempt):
            return None, PendingHeadOutcome(
                status="backoff_active",
                approval_id=req_id,
                wait_id=wait_id,
                approval_status=req_status,
                node_status=node_status,
                observed_head_sha=observation.last_observed_head_sha,
                backoff_until=normalise_timestamp(next_attempt),
            )
        return (
            _PendingSnapshot(
                scope=GraphResourceScope(namespace_id, graph_id, version_id),
                run_id=run_id,
                node_id=node_id,
                node_path=node_path,
                wait_id=wait_id,
                approval_id=req_id,
                bound_commit_sha=bound_sha,
                target_ref=observation.current.ref,
            ),
            None,
        )


async def _emit_event(
    connection: AsyncConnection,
    identifiers: IdentifierGenerator,
    scope: GraphResourceScope,
    run_id: str,
    node_id: str,
    kind: str,
    payload: JsonObject,
    now: datetime,
) -> None:
    await connection.execute(
        insert(event).values(
            id=identifiers.new(),
            namespace_id=scope.namespace_id,
            run_id=run_id,
            node_instance_id=node_id,
            attempt_id=None,
            kind=kind,
            actor={"kind": "system", "component": "scheduler"},
            payload=payload,
            at=now,
            created_at=now,
            updated_at=now,
        )
    )


async def _invalidate_pending_head(
    connection: AsyncConnection,
    identifiers: IdentifierGenerator,
    snapshot: _PendingSnapshot,
    observation: PendingHeadObservation,
    current_delivery: object,
    error_class: ErrorClass,
    reason: str,
    observed_head_sha: str | None,
    now: datetime,
) -> PendingHeadOutcome:
    updated_observation = PendingHeadObservation(
        current=None,
        bound_commit_sha=observation.bound_commit_sha,
        gate_digests=observation.gate_digests,
        last_observed_at=now,
        last_observed_head_sha=(
            observed_head_sha
            if observed_head_sha is not None
            else observation.last_observed_head_sha
        ),
        backoff=ObservationBackoff(),
    )
    observation_doc = _bounded_observation_document(updated_observation)
    await connection.execute(
        update(approval_request)
        .where(approval_request.c.id == snapshot.approval_id)
        .values(
            status=APPROVAL_STATUS_INVALIDATED,
            observed_head_sha=(
                observed_head_sha
                if observed_head_sha is not None
                else approval_request.c.observed_head_sha
            ),
            evaluation_error=_error_document(error_class, reason),
            delivery=_closed_delivery(current_delivery, snapshot.approval_id),
            updated_at=now,
        )
    )
    await connection.execute(
        update(wait)
        .where(wait.c.id == snapshot.wait_id)
        .values(
            status=WAIT_STATUS_CANCELLED,
            reason=_wait_reason(error_class, reason),
            observation=observation_doc,
            updated_at=now,
        )
    )
    await connection.execute(
        update(node_instance)
        .where(node_instance.c.id == snapshot.node_id)
        .values(status="failed", updated_at=now)
    )
    await connection.execute(
        update(run)
        .where(run.c.id == snapshot.run_id)
        .values(needs_scheduling=True, updated_at=now)
    )
    await _emit_event(
        connection,
        identifiers,
        snapshot.scope,
        snapshot.run_id,
        snapshot.node_id,
        "approval.invalidated",
        {
            "approval_id": snapshot.approval_id,
            "wait_id": snapshot.wait_id,
            "error_class": error_class.value,
            "reason": reason,
            "bound_commit_sha": snapshot.bound_commit_sha,
            "observed_head_sha": observed_head_sha,
        },
        now,
    )
    await _emit_event(
        connection,
        identifiers,
        snapshot.scope,
        snapshot.run_id,
        snapshot.node_id,
        "node.failed",
        {
            "node_path": snapshot.node_path,
            "reason": reason,
            "error_class": error_class.value,
        },
        now,
    )
    return PendingHeadOutcome(
        status="invalidated",
        approval_id=snapshot.approval_id,
        wait_id=snapshot.wait_id,
        approval_status=APPROVAL_STATUS_INVALIDATED,
        node_status="failed",
        observed_head_sha=observed_head_sha,
        error_class=error_class,
        reason=reason,
    )


async def observe_pending_head(
    database: Database,
    namespace_id: str,
    approval_id: str,
    vcs: HeadReader,
    vcs_context: ProtocolContext,
    clock: Clock,
    identifiers: IdentifierGenerator,
    *,
    wait_for_lock: bool = True,
) -> PendingHeadOutcome:
    if not is_identifier(namespace_id) or not is_identifier(approval_id):
        raise BoundApprovalInvalid("namespace and approval identifiers must be valid")
    snapshot, early = await _snapshot_pending_head(
        database, namespace_id, approval_id, clock
    )
    if early is not None:
        return early
    if snapshot is None:
        raise BoundApprovalConflict("pending_head snapshot was unavailable")
    observed_head: str | None = None
    vcs_error: str | None = None
    try:
        observed_head = await vcs.head_sha(snapshot.target_ref, vcs_context)
    except KoraProtocolError as error:
        if error.code in (MISSING_REF_CODE, UNREACHABLE_CODE):
            vcs_error = error.code
        else:
            raise
    if vcs_error is None and not is_commit_sha(observed_head):
        raise BoundApprovalInvalid("VCS head_sha returned an invalid commit SHA")
    async with database.transaction() as writer:
        if writer.dialect.name == POSTGRESQL and not (
            await writable_postgres_transaction(writer)
        ):
            raise BoundApprovalConflict(
                "bound approval requires a writable PostgreSQL transaction"
            )
        locks = TransitionLocks(writer)
        acquired = await locks.acquire_run(snapshot.run_id, wait=wait_for_lock)
        if not acquired:
            return PendingHeadOutcome(
                status="contended",
                approval_id=snapshot.approval_id,
                wait_id=snapshot.wait_id,
                approval_status=APPROVAL_STATUS_PENDING,
                node_status="waiting",
            )
        loaded = await _load_bound_row(writer, namespace_id, approval_id)
        if loaded is None:
            raise BoundApprovalConflict("bound approval request disappeared")
        (
            req_id,
            wait_id,
            _,
            _,
            run_id,
            graph_id,
            version_id,
            req_status,
            wait_status,
            node_status,
            bound_sha,
            current_delivery,
            raw_observation,
            run_status,
        ) = loaded
        if (run_id, graph_id, version_id) != (
            snapshot.run_id,
            snapshot.scope.graph_id,
            snapshot.scope.version_id,
        ):
            raise BoundApprovalConflict("bound approval scope changed during check")
        if (
            req_status != APPROVAL_STATUS_PENDING
            or wait_status != WAIT_STATUS_OPEN
            or node_status != "waiting"
            or run_status != "running"
        ):
            return _noop(req_id, wait_id, req_status, node_status)
        if bound_sha != snapshot.bound_commit_sha:
            raise BoundApprovalConflict("bound_commit_sha changed during check")
        observation = _parse_observation(raw_observation)
        if observation.bound_commit_sha != snapshot.bound_commit_sha:
            raise BoundApprovalConflict(
                "observation bound_commit_sha does not match approval request"
            )
        if observation.current is None:
            return _noop(
                req_id,
                wait_id,
                req_status,
                node_status,
                observation.last_observed_head_sha,
            )
        if observation.current.ref != snapshot.target_ref:
            raise BoundApprovalConflict("pending_head target ref changed during check")
        now = normalise_timestamp(clock())
        if vcs_error == MISSING_REF_CODE:
            return await _invalidate_pending_head(
                writer,
                identifiers,
                snapshot,
                observation,
                current_delivery,
                ErrorClass.ARTIFACT_INVALID,
                MISSING_REF_CODE,
                None,
                now,
            )
        if vcs_error == UNREACHABLE_CODE:
            existing_backoff = observation.backoff.next_attempt_at
            if existing_backoff is not None and now < normalise_timestamp(
                existing_backoff
            ):
                return PendingHeadOutcome(
                    status="backoff_active",
                    approval_id=snapshot.approval_id,
                    wait_id=snapshot.wait_id,
                    approval_status=APPROVAL_STATUS_PENDING,
                    node_status="waiting",
                    observed_head_sha=observation.last_observed_head_sha,
                    backoff_until=normalise_timestamp(existing_backoff),
                )
            failures = min(observation.backoff.failures + 1, MAX_BACKOFF_FAILURES)
            next_attempt = now + _backoff_delay(failures)
            updated_observation = PendingHeadObservation(
                current=observation.current,
                bound_commit_sha=observation.bound_commit_sha,
                gate_digests=observation.gate_digests,
                last_observed_at=observation.last_observed_at,
                last_observed_head_sha=observation.last_observed_head_sha,
                backoff=ObservationBackoff(
                    failures=failures,
                    next_attempt_at=next_attempt,
                    last_error_code=UNREACHABLE_CODE,
                ),
            )
            await writer.execute(
                update(wait)
                .where(wait.c.id == snapshot.wait_id)
                .values(
                    observation=_bounded_observation_document(updated_observation),
                    updated_at=now,
                )
            )
            return PendingHeadOutcome(
                status="retry_backoff",
                approval_id=snapshot.approval_id,
                wait_id=snapshot.wait_id,
                approval_status=APPROVAL_STATUS_PENDING,
                node_status="waiting",
                observed_head_sha=observation.last_observed_head_sha,
                reason=UNREACHABLE_CODE,
                backoff_until=next_attempt,
            )
        if not is_commit_sha(observed_head):
            raise BoundApprovalInvalid("VCS head_sha returned an invalid commit SHA")
        if observed_head != snapshot.bound_commit_sha:
            return await _invalidate_pending_head(
                writer,
                identifiers,
                snapshot,
                observation,
                current_delivery,
                ErrorClass.CANDIDATE_MOVED,
                CANDIDATE_MOVED_CODE,
                observed_head,
                now,
            )
        updated_observation = PendingHeadObservation(
            current=observation.current,
            bound_commit_sha=observation.bound_commit_sha,
            gate_digests=observation.gate_digests,
            last_observed_at=now,
            last_observed_head_sha=observed_head,
            backoff=ObservationBackoff(),
        )
        await writer.execute(
            update(wait)
            .where(wait.c.id == snapshot.wait_id)
            .values(
                observation=_bounded_observation_document(updated_observation),
                updated_at=now,
            )
        )
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == snapshot.approval_id)
            .values(observed_head_sha=observed_head, updated_at=now)
        )
        return PendingHeadOutcome(
            status="unchanged",
            approval_id=snapshot.approval_id,
            wait_id=snapshot.wait_id,
            approval_status=APPROVAL_STATUS_PENDING,
            node_status="waiting",
            observed_head_sha=observed_head,
        )
