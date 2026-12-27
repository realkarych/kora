import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Annotated, Final, Literal, Protocol, Self, TypeGuard, cast

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)
from sqlalchemy import Select, func, insert, select, update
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
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.repair_plan import repair_evidence_matches, repair_trigger_matches
from kora.engine.writer_mode import writable_postgres_transaction
from kora.ir.cost import RunCost
from kora.ir.json import JsonObjectField, parse_json_object
from kora.ir.node import ErrorClass
from kora.ir.scalars import NodeId
from kora.ir.vcs_ref import VcsRef, VcsRefValidationError
from kora.protocols.authentication import Principal
from kora.protocols.boundary import BoundaryModel
from kora.protocols.common import ProtocolContext
from kora.protocols.draft_action import (
    ActionReason,
    PullNumber,
    PullUrl,
    RepositoryId,
    safe_draft_url,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import (
    INSTANT_SIZE,
    NULL_SIZE,
    Identifier,
    Instant,
    Sha256,
    text_size,
)
from kora.protocols.inbox import (
    BoundApprovalError as WireBoundApprovalError,
)
from kora.protocols.inbox import (
    BoundApprovalFilter,
    BoundApprovalItem,
    BoundApprovalStatus,
    BoundInboxAnswer,
)

OBJECT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
)
ERROR_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{0,63}$"
GATE_KEY_PATTERN: Final[str] = r"^[a-z][a-z0-9_.:-]{0,63}$"
CHANNEL_PATTERN: Final[str] = r"^[a-z][a-z0-9_.-]{0,63}$"

MAX_GATE_DIGESTS: Final[int] = 32
MAX_BOUND_DIGESTS_BYTES: Final[int] = 4_096
MAX_FORM_BYTES: Final[int] = 16_384
MAX_EVALUATION_ERROR_BYTES: Final[int] = 4_096
MAX_OBSERVATION_BYTES: Final[int] = 65_536
DRAFT_ACTION_RESERVE_BYTES: Final[int] = 1_024
MAX_BACKOFF_FAILURES: Final[int] = 1_000_000
BASE_BACKOFF_SECONDS: Final[int] = 5
MAX_BACKOFF_SECONDS: Final[int] = 300
MAX_BACKOFF_EXPONENT: Final[int] = 16

WAIT_KIND_APPROVAL: Final[str] = "approval"
WAIT_STATUS_OPEN: Final[str] = "open"
WAIT_STATUS_RESOLVED: Final[str] = "resolved"
WAIT_STATUS_EXPIRED: Final[str] = "expired"
WAIT_STATUS_CANCELLED: Final[str] = "cancelled"
APPROVAL_STATUS_PENDING: Final[str] = "pending"
APPROVAL_STATUS_APPROVED: Final[str] = "approved"
APPROVAL_STATUS_REJECTED: Final[str] = "rejected"
APPROVAL_STATUS_EXPIRED: Final[str] = "expired"
APPROVAL_STATUS_INVALIDATED: Final[str] = "invalidated"
MAX_BOUND_LIST_LIMIT: Final[int] = 25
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


class DraftActionObservation(BoundaryModel):
    approval_id: Identifier
    bound_commit_sha: CommitSha
    intent_digest: Sha256
    create_attempted: StrictBool
    create_in_progress: StrictBool = False
    acknowledged_create: StrictBool
    status: Literal["created", "observed", "refused", "unknown", "reconciled"]
    observed_head_sha: CommitSha | None
    external_id: RepositoryId | None
    number: PullNumber | None
    url: PullUrl | None
    reason: ActionReason
    error_class: ErrorClass | None
    observed_at: Instant

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if self.acknowledged_create and not self.create_attempted:
            raise ValueError("unexpected create acknowledgement")
        if self.create_in_progress and (
            self.status != "unknown"
            or self.reason != "create_outcome_unknown"
            or self.acknowledged_create
        ):
            raise ValueError("inconsistent outstanding create")
        if self.status == "unknown":
            if (
                self.external_id is not None
                or self.number is not None
                or self.error_class is not None
            ):
                raise ValueError("unexpected evidence for unknown dispatch")
            if self.create_attempted:
                if (
                    self.reason
                    not in (
                        "create_outcome_unknown",
                        "create_timeout",
                        "vcs_error",
                        "vcs_remote_unreachable",
                    )
                    or self.observed_head_sha != self.bound_commit_sha
                ):
                    raise ValueError("inconsistent create evidence")
            elif self.reason == "head_check_timeout":
                if self.observed_head_sha is not None:
                    raise ValueError("unexpected head for timed out check")
            elif self.reason == "precreate_timeout":
                if self.observed_head_sha != self.bound_commit_sha:
                    raise ValueError("missing verified head for precreate timeout")
            elif (
                self.reason != "precreate_unresolved"
                or self.observed_head_sha not in (None, self.bound_commit_sha)
            ):
                raise ValueError("missing evidence of precreate failure")
        if self.status == "created" and not self.acknowledged_create:
            raise ValueError("missing create acknowledgement")
        if self.status == "reconciled" and not self.create_attempted:
            raise ValueError("missing dispatch")
        if self.status in ("created", "observed", "reconciled"):
            if (
                self.observed_head_sha != self.bound_commit_sha
                or self.number is None
                or self.external_id is None
                or self.error_class is not None
            ):
                raise ValueError("inconsistent draft evidence")
        elif self.url is not None:
            raise ValueError("unconfirmed draft link")
        if self.url is not None and safe_draft_url(self.url, self.number) is None:
            raise ValueError("invalid draft link")
        return self


PublicationStage = Literal["publishing", "published", "creating", "lookup", "closed"]


class RepairPublication(BoundaryModel):
    version: Literal[1] = 1
    stage: PublicationStage
    push_account_id: RepositoryId | None


class PendingHeadObservation(BoundaryModel):
    version: Literal[1] = 1
    current: PendingHeadTarget | None = None
    bound_commit_sha: CommitSha
    gate_digests: dict[GateKey, Sha256]
    last_observed_at: Instant | None = None
    last_observed_head_sha: CommitSha | None = None
    backoff: ObservationBackoff = Field(default_factory=ObservationBackoff)
    draft_action: DraftActionObservation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    repair_publication: RepairPublication | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_consistency(self) -> Self:
        proof, action = self.repair_publication, self.draft_action
        if proof is not None and (
            action is None
            or "repair.initiator" not in self.gate_digests
            or self.current is None
            or self.current.ref.pushed_by.kind != "local_service"
            or action.create_in_progress != (proof.stage == "creating")
            or (
                proof.stage in ("published", "creating", "lookup")
                and proof.push_account_id is None
            )
            or (proof.stage == "publishing" and proof.push_account_id is not None)
            or (action.create_attempted and proof.push_account_id is None)
            or (
                action.status in ("created", "reconciled")
                and not action.create_attempted
            )
            or action.status == "observed"
            or (proof.stage != "closed" and action.status != "unknown")
            or (
                proof.stage != "closed"
                and action.create_attempted != (proof.stage in ("creating", "lookup"))
            )
        ):
            raise ValueError("invalid publication stage")
        _check_gate_digests_bounds(self.gate_digests)
        if (
            self.draft_action is not None
            and self.draft_action.bound_commit_sha != self.bound_commit_sha
        ):
            raise ValueError("draft action must match the approved commit")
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
    gate_digests: dict[str, str]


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


def bounded_observation_document(
    observation: PendingHeadObservation,
    *,
    transition: Literal["open", "resolve"] | None = None,
) -> JsonObject:
    document = cast(JsonObject, observation.model_dump(mode="json"))
    size = _canonical_json_size(document)
    if transition == "open":
        size += INSTANT_SIZE - NULL_SIZE
        size += text_size(observation.bound_commit_sha) - NULL_SIZE
        size += DRAFT_ACTION_RESERVE_BYTES
    elif transition == "resolve" and size > MAX_OBSERVATION_BYTES:
        document["last_observed_at"] = None
        document["last_observed_head_sha"] = None
        size = _canonical_json_size(document)
    if size > MAX_OBSERVATION_BYTES:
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


def _parse_observation(
    raw: object, bound_sha: str, bound_digests: dict[str, str]
) -> PendingHeadObservation:
    if raw is None:
        raise BoundApprovalInvalid("pending_head observation is missing or oversized")
    try:
        payload: object = parse_json(raw) if isinstance(raw, str) else raw
        parsed = PendingHeadObservation.model_validate(payload)
        bounded_observation_document(parsed)
    except (ValueError, VcsRefValidationError, RecursionError):
        raise BoundApprovalInvalid("pending_head observation is invalid") from None
    if parsed.bound_commit_sha != bound_sha:
        raise BoundApprovalConflict(
            "observation bound_commit_sha does not match approval request"
        )
    if parsed.gate_digests != bound_digests:
        raise BoundApprovalConflict("gate digests disagree with the approval request")
    return parsed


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
    observation_doc = bounded_observation_document(observation, transition="open")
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
        object,
    ]
    | None
):
    req, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
    digests_text, _ = payload_projection(
        connection, req.bound_digests, MAX_BOUND_DIGESTS_BYTES
    )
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
            digests_text,
            req.bound_digests.is_not(None),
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
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    if row[14] is None and row[15]:
        raise BoundApprovalInvalid("bound_digests is oversized")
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
        row[14],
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
            raw_digests,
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
        observation = _parse_observation(
            raw_observation, bound_sha, _parse_optional_digests(raw_digests)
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
                gate_digests=observation.gate_digests,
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
    observation_doc = bounded_observation_document(updated_observation)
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
        await writer.execute(select(1))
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
            node_id,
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
            raw_digests,
        ) = loaded
        if (run_id, graph_id, version_id, node_id, wait_id) != (
            snapshot.run_id,
            snapshot.scope.graph_id,
            snapshot.scope.version_id,
            snapshot.node_id,
            snapshot.wait_id,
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
        observation = _parse_observation(
            raw_observation,
            snapshot.bound_commit_sha,
            _parse_optional_digests(raw_digests),
        )
        if observation.gate_digests != snapshot.gate_digests:
            raise BoundApprovalConflict("gate digests changed during check")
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
                    observation=bounded_observation_document(updated_observation),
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
                observation=bounded_observation_document(updated_observation),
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


BoundResolutionStatus = Literal[
    "approved", "rejected", "expired", "invalidated", "stale", "contended"
]


@dataclass(frozen=True, slots=True)
class BoundApprovalRecord:
    """Loaded commit-bound approval request and its current observation state."""

    scope: GraphResourceScope
    run_id: str
    node_id: str
    node_path: str
    wait_id: str
    item: BoundApprovalItem
    cost: RunCost | None
    wait_status: str
    node_status: str
    run_status: str
    evidence_valid: bool

    @property
    def revision(self) -> str:
        return self.item.revision()


@dataclass(frozen=True, slots=True)
class BoundApprovalSnapshot:
    """Pre-VCS snapshot of a pending commit-bound approval ready for response."""

    scope: GraphResourceScope
    run_id: str
    node_id: str
    node_path: str
    wait_id: str
    approval_id: str
    bound_commit_sha: str
    target_ref: VcsRef | None
    revision: str
    wake_at: datetime | None


@dataclass(frozen=True, slots=True)
class BoundApprovalResolution:
    """Outcome of attempting to resolve or invalidate a bound approval."""

    status: BoundResolutionStatus
    approval_id: str
    wait_id: str | None
    approval_status: str
    node_status: str | None
    bound_commit_sha: str | None
    observed_head_sha: str | None = None
    error_class: ErrorClass | None = None
    reason: str | None = None


def _parse_json_dict(raw: object, *, max_bytes: int, label: str) -> JsonObject:
    if raw is None:
        raise BoundApprovalInvalid(f"{label} is missing or oversized")
    try:
        payload: object = parse_json(raw) if isinstance(raw, str) else raw
        parsed = parse_json_object(payload, max_bytes=max_bytes)
    except (ValueError, RecursionError):
        raise BoundApprovalInvalid(f"{label} is invalid") from None
    return parsed


def _parse_optional_cost(
    raw: object, version: object
) -> tuple[RunCost | None, str | None]:
    if not isinstance(raw, str):
        raise BoundApprovalInvalid(
            "bound approval cost snapshot is missing or oversized"
        )
    if version is not None and version != 1:
        raise BoundApprovalInvalid("run_cost_version is unsupported")
    try:
        payload = parse_json(raw)
        if version is None:
            if len(canonical_json(payload).encode("utf-8")) > RunCost.byte_limit:
                raise ValueError
            return None, None
        cost = RunCost.model_validate(payload)
    except (ValidationError, ValueError, RecursionError):
        raise BoundApprovalInvalid("bound approval cost snapshot is invalid") from None
    digest = sha256(cost.model_dump_json().encode("utf-8")).hexdigest()
    return cost, digest


def _parse_optional_error(
    raw: object, *, present: bool
) -> WireBoundApprovalError | None:
    if not present:
        return None
    if raw is None:
        raise BoundApprovalInvalid("evaluation_error is missing or oversized")
    try:
        payload: object = parse_json(raw) if isinstance(raw, str) else raw
        parsed = parse_json_object(payload, max_bytes=MAX_EVALUATION_ERROR_BYTES)
        error_class = parsed.get("error_class")
        reason = parsed.get("reason")
        if (
            set(parsed.keys()) != {"error_class", "reason"}
            or not isinstance(error_class, str)
            or not isinstance(reason, str)
        ):
            raise BoundApprovalInvalid("evaluation_error is invalid")
        return WireBoundApprovalError(
            error_class=ErrorClass(error_class),
            reason=reason,
        )
    except (ValueError, RecursionError):
        raise BoundApprovalInvalid("evaluation_error is invalid") from None


def _parse_bound_status(value: str) -> BoundApprovalStatus:
    if value in ("pending", "approved", "rejected", "expired", "invalidated"):
        return value
    raise BoundApprovalInvalid("bound approval status is invalid")


def _parse_optional_digests(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    parsed = _parse_json_dict(
        raw, max_bytes=MAX_BOUND_DIGESTS_BYTES, label="bound_digests"
    )
    digests: dict[str, str] = {}
    for key, value in parsed.items():
        if not isinstance(value, str):
            raise BoundApprovalInvalid("bound_digests contains a non-string value")
        digests[key] = value
    return dict(sorted(digests.items()))


def _build_bound_record(
    namespace_id: str,
    row: tuple[object, ...],
) -> BoundApprovalRecord:
    (
        approval_id,
        wait_id,
        node_id,
        node_path,
        run_id,
        graph_id,
        version_id,
        channel,
        req_status,
        wake_at,
        context_id,
        bound_sha,
        raw_digests,
        observed_sha,
        raw_form,
        cost_version,
        raw_cost,
        raw_observation,
        raw_error,
        error_present,
        wait_status,
        node_status,
        run_status,
        digests_present,
        observation_present,
        context_present,
        already_answered,
        wait_error,
    ) = row
    if not isinstance(bound_sha, str) or not is_commit_sha(bound_sha):
        raise BoundApprovalInvalid("approval request is not commit-bound")
    if raw_digests is None and digests_present:
        raise BoundApprovalInvalid("bound_digests is oversized")
    bound_digests = _parse_optional_digests(raw_digests)
    form = _parse_json_dict(raw_form, max_bytes=MAX_FORM_BYTES, label="form")
    cost, cost_digest = _parse_optional_cost(raw_cost, cost_version)
    target_ref: VcsRef | None = None
    observation = None
    if observation_present:
        observation = _parse_observation(raw_observation, bound_sha, bound_digests)
        if observation.current is not None:
            target_ref = observation.current.ref
    parsed_error = _parse_optional_error(raw_error, present=bool(error_present))
    context_artifact = (
        context_id
        if isinstance(context_id, str) and is_identifier(context_id)
        else None
    )
    if req_status == APPROVAL_STATUS_PENDING and (
        not digests_present
        or not context_present
        or context_artifact is None
        or target_ref is None
        or observation is None
        or observation.draft_action is not None
        or parsed_error is not None
        or wait_error
        or already_answered
        or observed_sha != observation.last_observed_head_sha
        or observed_sha not in (None, bound_sha)
    ):
        raise BoundApprovalConflict("pending approval evidence is inconsistent")
    deadline = None if wake_at is None else normalise_timestamp(cast(datetime, wake_at))
    observed = (
        str(observed_sha)
        if isinstance(observed_sha, str) and is_commit_sha(observed_sha)
        else None
    )
    item = BoundApprovalItem(
        id=str(approval_id),
        run_id="run_" + str(run_id),
        graph_version_id="gv_" + str(version_id),
        step=str(node_path),
        channel=str(channel),
        status=_parse_bound_status(str(req_status)),
        deadline=deadline,
        context_artifact_version_id=context_artifact,
        bound_commit_sha=bound_sha,
        bound_digests=bound_digests,
        observed_head_sha=observed,
        target_ref=target_ref,
        form=JsonObjectField(form),
        cost_digest=cost_digest,
        error=parsed_error,
    )
    evidence_valid = repair_evidence_matches(item)
    if item.status == "pending" and not evidence_valid:
        item = BoundApprovalItem.model_validate(
            {
                **item.model_dump(mode="json", exclude={"form"}),
                "form": {"kind": "unavailable"},
            }
        )
    return BoundApprovalRecord(
        scope=GraphResourceScope(namespace_id, str(graph_id), str(version_id)),
        run_id=str(run_id),
        node_id=str(node_id),
        node_path=str(node_path),
        wait_id=str(wait_id),
        item=item,
        cost=cost,
        wait_status=str(wait_status),
        node_status=str(node_status),
        run_status=str(run_status),
        evidence_valid=evidence_valid,
    )


def _bound_record_statement(
    connection: AsyncConnection, namespace_id: str
) -> Select[tuple[object, ...]]:
    req, timer, node, parent = approval_request.c, wait.c, node_instance.c, run.c
    digests_text, _ = payload_projection(
        connection, req.bound_digests, MAX_BOUND_DIGESTS_BYTES
    )
    form_text, _ = payload_projection(connection, req.form, MAX_FORM_BYTES)
    cost_text, _ = payload_projection(connection, req.run_cost, RunCost.byte_limit)
    observation_text, _ = payload_projection(
        connection, timer.observation, MAX_OBSERVATION_BYTES
    )
    error_text, _ = payload_projection(
        connection, req.evaluation_error, MAX_EVALUATION_ERROR_BYTES
    )
    consumed_context = (
        func.jsonb_extract_path_text(node.consumed_versions, "context")
        if connection.dialect.name == POSTGRESQL
        else func.json_extract(node.consumed_versions, "$.context")
    )
    return cast(
        Select[tuple[object, ...]],
        (
            select(
                req.id,
                timer.id,
                node.id,
                node.node_path,
                parent.id,
                parent.graph_id,
                parent.graph_version_id,
                req.channel,
                req.status,
                timer.wake_at,
                req.context_artifact_version_id,
                req.bound_commit_sha,
                digests_text,
                req.observed_head_sha,
                form_text,
                req.run_cost_version,
                cost_text,
                observation_text,
                error_text,
                req.evaluation_error.is_not(None),
                timer.status,
                node.status,
                parent.status,
                req.bound_digests.is_not(None),
                timer.observation.is_not(None),
                select(artifact_version.c.id)
                .where(
                    artifact_version.c.id == req.context_artifact_version_id,
                    artifact_version.c.id == consumed_context,
                    artifact_version.c.run_id == parent.id,
                    artifact_version.c.status == "published",
                    artifact_version.c.payload_state == "present",
                )
                .exists(),
                req.approver.is_not(None) | req.response.is_not(None),
                timer.evaluation_error.is_not(None),
            )
            .select_from(
                approval_request.join(wait, req.wait_id == timer.id)
                .join(node_instance, req.node_instance_id == node.id)
                .join(run, node.run_id == parent.id)
            )
            .where(
                parent.namespace_id == namespace_id,
                req.bound_commit_sha.is_not(None),
                timer.kind == WAIT_KIND_APPROVAL,
                timer.node_instance_id == node.id,
            )
        ),
    )


async def read_bound_approval(
    connection: AsyncConnection,
    namespace_id: str,
    approval_id: str,
) -> BoundApprovalRecord | None:
    """Read one commit-bound approval request scoped to a namespace."""
    if not is_identifier(namespace_id) or not is_identifier(approval_id):
        raise BoundApprovalInvalid("namespace and approval identifiers must be valid")
    statement = (
        _bound_record_statement(connection, namespace_id)
        .where(approval_request.c.id == approval_id)
        .limit(1)
    )
    row = (await connection.execute(statement)).one_or_none()
    if row is None:
        return None
    return _build_bound_record(namespace_id, tuple(row))


async def list_bound_approvals(
    connection: AsyncConnection,
    namespace_id: str,
    *,
    cursor: str | None = None,
    status: BoundApprovalFilter = "pending",
    limit: int = MAX_BOUND_LIST_LIMIT,
    team: bool = False,
) -> tuple[list[BoundApprovalRecord], str | None]:
    """List a bounded keyset-paginated page of commit-bound approvals."""
    if not is_identifier(namespace_id):
        raise BoundApprovalInvalid("namespace identifier must be valid")
    if type(limit) is not int or not 1 <= limit <= MAX_BOUND_LIST_LIMIT:
        raise BoundApprovalInvalid("bound approval page limit must be 1 to 25")
    if status not in (
        "pending",
        "approved",
        "rejected",
        "expired",
        "invalidated",
        "all",
    ):
        raise BoundApprovalInvalid("bound approval status filter is invalid")
    base = _bound_record_statement(connection, namespace_id)
    visible = base.where(GraphAccounts().current_run_binding()) if team else base
    if cursor is not None:
        if not is_identifier(cursor):
            raise BoundApprovalInvalid("cursor must be a valid identifier")
        boundary = visible.where(approval_request.c.id == cursor)
        if not await connection.scalar(select(boundary.exists())):
            raise BoundApprovalConflict("bound approval cursor was not found")
        visible = visible.where(approval_request.c.id > cursor)
    if status != "all":
        base = base.where(approval_request.c.status == status)
        visible = visible.where(approval_request.c.status == status)
    rows = (
        await connection.execute(
            visible.order_by(approval_request.c.id).limit(limit + 1)
        )
    ).all()
    if (
        team
        and cursor is None
        and not rows
        and await connection.scalar(select(base.exists()))
    ):
        raise GraphAccountRejected()
    page = [_build_bound_record(namespace_id, tuple(row)) for row in rows[:limit]]
    next_cursor = page[-1].item.id if len(rows) > limit and page else None
    return page, next_cursor


async def snapshot_bound_approval(
    database: Database,
    namespace_id: str,
    approval_id: str,
    expected_revision: str,
    clock: Clock,
) -> tuple[BoundApprovalSnapshot | None, BoundApprovalResolution | None]:
    """Read a bound approval snapshot before any external VCS head check."""
    if not is_identifier(namespace_id) or not is_identifier(approval_id):
        raise BoundApprovalInvalid("namespace and approval identifiers must be valid")
    async with database.read_transaction() as reader:
        record = await read_bound_approval(reader, namespace_id, approval_id)
        if record is None:
            return None, BoundApprovalResolution(
                status="stale",
                approval_id=approval_id,
                wait_id=None,
                approval_status="missing",
                node_status=None,
                bound_commit_sha=None,
            )
        error = record.item.error
        if (
            record.item.status != APPROVAL_STATUS_PENDING
            or record.wait_status != WAIT_STATUS_OPEN
            or record.node_status != "waiting"
            or record.run_status != "running"
        ):
            return None, BoundApprovalResolution(
                status="stale",
                approval_id=record.item.id,
                wait_id=record.wait_id,
                approval_status=record.item.status,
                node_status=record.node_status,
                bound_commit_sha=record.item.bound_commit_sha,
                observed_head_sha=record.item.observed_head_sha,
                error_class=None if error is None else error.error_class,
                reason=None if error is None else error.reason,
            )
        if not record.evidence_valid:
            raise BoundApprovalConflict("repair evidence is inconsistent")
        if record.revision != expected_revision:
            return None, BoundApprovalResolution(
                status="stale",
                approval_id=record.item.id,
                wait_id=record.wait_id,
                approval_status=record.item.status,
                node_status=record.node_status,
                bound_commit_sha=record.item.bound_commit_sha,
                observed_head_sha=record.item.observed_head_sha,
            )
        now = normalise_timestamp(clock())
        wake_at = record.item.deadline
        if wake_at is not None and now >= wake_at:
            return (
                BoundApprovalSnapshot(
                    scope=record.scope,
                    run_id=record.run_id,
                    node_id=record.node_id,
                    node_path=record.node_path,
                    wait_id=record.wait_id,
                    approval_id=record.item.id,
                    bound_commit_sha=record.item.bound_commit_sha,
                    target_ref=None,
                    revision=record.revision,
                    wake_at=wake_at,
                ),
                None,
            )
        return (
            BoundApprovalSnapshot(
                scope=record.scope,
                run_id=record.run_id,
                node_id=record.node_id,
                node_path=record.node_path,
                wait_id=record.wait_id,
                approval_id=record.item.id,
                bound_commit_sha=record.item.bound_commit_sha,
                target_ref=record.item.target_ref,
                revision=record.revision,
                wake_at=wake_at,
            ),
            None,
        )


async def expire_repair_review(context: ExpiryContext) -> bool:
    request, ticket, node = approval_request.c, wait.c, node_instance.c
    query = (
        select(request.id)
        .select_from(
            node_instance.join(wait, ticket.node_instance_id == node.id).join(
                approval_request, request.wait_id == ticket.id
            )
        )
        .where(
            node.run_id == context.run_id,
            node.kind == "human_input",
            node.status == "waiting",
            ticket.status == WAIT_STATUS_OPEN,
            ticket.kind == WAIT_KIND_APPROVAL,
            ticket.wake_at <= normalise_timestamp(context.clock()),
            request.node_instance_id == node.id,
            request.status == APPROVAL_STATUS_PENDING,
            request.bound_commit_sha.is_not(None),
            request.bound_digests["repair.initiator"].as_string().is_not(None),
        )
        .limit(2)
    )
    requests = (await context.connection.scalars(query)).all()
    if len(requests) != 1:
        return False
    result = await resolve_bound_approval(context, requests[0])
    return result.status == "expired"


async def resolve_bound_approval(
    context: ExpiryContext,
    approval_id: str,
    *,
    reply: tuple[Principal, BoundInboxAnswer, Callable[[], bool]] | None = None,
    observed_head_sha: str | None = None,
    vcs_error: str | None = None,
    expected_target_ref: VcsRef | None = None,
) -> BoundApprovalResolution:
    """Resolve, expire, or invalidate a commit-bound approval under the run lock."""
    await _require_writer_scope(context)
    if not is_identifier(approval_id):
        raise BoundApprovalInvalid("approval identifier is invalid")
    if observed_head_sha is not None and not is_commit_sha(observed_head_sha):
        raise BoundApprovalInvalid("observed_head_sha must be a 40 or 64 hex SHA")
    connection = context.connection
    record = await read_bound_approval(
        connection, context.scope.namespace_id, approval_id
    )
    if (
        record is None
        or record.scope != context.scope
        or record.run_id != context.run_id
    ):
        return BoundApprovalResolution(
            status="stale",
            approval_id=approval_id,
            wait_id=None,
            approval_status="missing",
            node_status=None,
            bound_commit_sha=None,
        )
    loaded = await _load_bound_row(connection, context.scope.namespace_id, approval_id)
    if loaded is None:
        return BoundApprovalResolution(
            status="stale",
            approval_id=approval_id,
            wait_id=record.wait_id,
            approval_status="missing",
            node_status=record.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
        )
    current_delivery = loaded[11]
    raw_observation = loaded[12]
    error = record.item.error
    if (
        record.item.status != APPROVAL_STATUS_PENDING
        or record.wait_status != WAIT_STATUS_OPEN
        or record.node_status != "waiting"
        or record.run_status != "running"
    ):
        return BoundApprovalResolution(
            status="stale",
            approval_id=record.item.id,
            wait_id=record.wait_id,
            approval_status=record.item.status,
            node_status=record.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=record.item.observed_head_sha,
            error_class=None if error is None else error.error_class,
            reason=None if error is None else error.reason,
        )
    observation = _parse_observation(
        raw_observation, record.item.bound_commit_sha, record.item.bound_digests
    )
    now = normalise_timestamp(context.clock())
    if record.item.deadline is not None and now >= record.item.deadline:
        closed_observation = PendingHeadObservation(
            current=None,
            bound_commit_sha=observation.bound_commit_sha,
            gate_digests=observation.gate_digests,
            last_observed_at=observation.last_observed_at,
            last_observed_head_sha=observation.last_observed_head_sha,
            backoff=ObservationBackoff(),
        )
        await connection.execute(
            update(approval_request)
            .where(approval_request.c.id == record.item.id)
            .values(
                status=APPROVAL_STATUS_EXPIRED,
                delivery=_closed_delivery(current_delivery, record.item.id),
                updated_at=now,
            )
        )
        await connection.execute(
            update(wait)
            .where(wait.c.id == record.wait_id)
            .values(
                status=WAIT_STATUS_EXPIRED,
                observation=bounded_observation_document(closed_observation),
                updated_at=now,
            )
        )
        await connection.execute(
            update(node_instance)
            .where(node_instance.c.id == record.node_id)
            .values(status="failed", updated_at=now)
        )
        await connection.execute(
            update(run)
            .where(run.c.id == record.run_id)
            .values(needs_scheduling=True, updated_at=now)
        )
        await context.event(
            "approval.expired",
            {
                "approval_id": record.item.id,
                "wait_id": record.wait_id,
                "bound_commit_sha": record.item.bound_commit_sha,
            },
            now,
            record.node_id,
        )
        await context.event(
            "node.failed",
            {"node_path": record.node_path, "reason": "approval_expired"},
            now,
            record.node_id,
        )
        return BoundApprovalResolution(
            status="expired",
            approval_id=record.item.id,
            wait_id=record.wait_id,
            approval_status=APPROVAL_STATUS_EXPIRED,
            node_status="failed",
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=record.item.observed_head_sha,
        )
    if observation.current is None:
        return BoundApprovalResolution(
            status="stale",
            approval_id=record.item.id,
            wait_id=record.wait_id,
            approval_status=record.item.status,
            node_status=record.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=record.item.observed_head_sha,
        )
    if not record.evidence_valid or not await repair_trigger_matches(
        connection, record.item
    ):
        raise BoundApprovalConflict("repair evidence is inconsistent")
    active_target_ref = observation.current.ref
    if expected_target_ref is not None and active_target_ref != expected_target_ref:
        raise BoundApprovalConflict("pending_head target ref changed during resolution")
    if reply is not None:
        if expected_target_ref is None or not (
            (vcs_error is None and observed_head_sha is not None)
            or (vcs_error == MISSING_REF_CODE and observed_head_sha is None)
        ):
            raise BoundApprovalConflict("missing verification of the target ref")
        _, reply_answer, reply_active = reply
        if reply_answer.revision != record.revision or not reply_active():
            return BoundApprovalResolution(
                status="stale",
                approval_id=record.item.id,
                wait_id=record.wait_id,
                approval_status=record.item.status,
                node_status=record.node_status,
                bound_commit_sha=record.item.bound_commit_sha,
                observed_head_sha=record.item.observed_head_sha,
            )
    if vcs_error == MISSING_REF_CODE:
        invalidated = await _invalidate_pending_head(
            connection,
            context.identifiers,
            _PendingSnapshot(
                scope=record.scope,
                run_id=record.run_id,
                node_id=record.node_id,
                node_path=record.node_path,
                wait_id=record.wait_id,
                approval_id=record.item.id,
                bound_commit_sha=record.item.bound_commit_sha,
                target_ref=active_target_ref,
                gate_digests=observation.gate_digests,
            ),
            observation,
            current_delivery,
            ErrorClass.ARTIFACT_INVALID,
            MISSING_REF_CODE,
            None,
            now,
        )
        return BoundApprovalResolution(
            status="invalidated",
            approval_id=invalidated.approval_id,
            wait_id=invalidated.wait_id,
            approval_status=invalidated.approval_status,
            node_status=invalidated.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=record.item.observed_head_sha,
            error_class=invalidated.error_class,
            reason=invalidated.reason,
        )
    if (
        observed_head_sha is not None
        and observed_head_sha != record.item.bound_commit_sha
    ):
        invalidated = await _invalidate_pending_head(
            connection,
            context.identifiers,
            _PendingSnapshot(
                scope=record.scope,
                run_id=record.run_id,
                node_id=record.node_id,
                node_path=record.node_path,
                wait_id=record.wait_id,
                approval_id=record.item.id,
                bound_commit_sha=record.item.bound_commit_sha,
                target_ref=active_target_ref,
                gate_digests=observation.gate_digests,
            ),
            observation,
            current_delivery,
            ErrorClass.CANDIDATE_MOVED,
            CANDIDATE_MOVED_CODE,
            observed_head_sha,
            now,
        )
        return BoundApprovalResolution(
            status="invalidated",
            approval_id=invalidated.approval_id,
            wait_id=invalidated.wait_id,
            approval_status=invalidated.approval_status,
            node_status=invalidated.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=invalidated.observed_head_sha,
            error_class=invalidated.error_class,
            reason=invalidated.reason,
        )
    if reply is None:
        return BoundApprovalResolution(
            status="stale",
            approval_id=record.item.id,
            wait_id=record.wait_id,
            approval_status=record.item.status,
            node_status=record.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=record.item.observed_head_sha,
        )
    principal, answer, active = reply
    if answer.revision != record.revision or not active():
        return BoundApprovalResolution(
            status="stale",
            approval_id=record.item.id,
            wait_id=record.wait_id,
            approval_status=record.item.status,
            node_status=record.node_status,
            bound_commit_sha=record.item.bound_commit_sha,
            observed_head_sha=record.item.observed_head_sha,
        )
    if (
        record.item.bound_digests.get("repair.initiator")
        == sha256(principal.owner.encode()).hexdigest()
    ):
        raise GraphAccountRejected()
    approved = answer.decision == "approve"
    new_status: Literal["approved", "rejected"] = "approved" if approved else "rejected"
    new_node_status = "succeeded" if approved else "failed"
    closed_observation = PendingHeadObservation(
        current=observation.current,
        bound_commit_sha=observation.bound_commit_sha,
        gate_digests=observation.gate_digests,
        last_observed_at=now,
        last_observed_head_sha=observed_head_sha,
        backoff=ObservationBackoff(),
    )
    actor: JsonObject = {
        "kind": "user",
        "owner": principal.owner,
        "token_id": principal.token_id,
    }
    response_doc: JsonObject = {"version": 2, **answer.model_dump(mode="json")}
    await connection.execute(
        update(approval_request)
        .where(approval_request.c.id == record.item.id)
        .values(
            status=new_status,
            response=response_doc,
            approver=actor,
            observed_head_sha=observed_head_sha,
            delivery=_closed_delivery(current_delivery, record.item.id),
            updated_at=now,
        )
    )
    await connection.execute(
        update(wait)
        .where(wait.c.id == record.wait_id)
        .values(
            status=WAIT_STATUS_RESOLVED,
            observation=bounded_observation_document(
                closed_observation, transition="resolve"
            ),
            updated_at=now,
        )
    )
    await connection.execute(
        update(node_instance)
        .where(node_instance.c.id == record.node_id)
        .values(status=new_node_status, updated_at=now)
    )
    await connection.execute(
        update(run)
        .where(run.c.id == record.run_id)
        .values(needs_scheduling=True, updated_at=now)
    )
    await connection.execute(
        insert(event).values(
            id=context.identifiers.new(),
            namespace_id=context.scope.namespace_id,
            run_id=record.run_id,
            node_instance_id=record.node_id,
            attempt_id=None,
            kind="approval.responded",
            actor=actor,
            payload={
                "approval_id": record.item.id,
                "wait_id": record.wait_id,
                "status": new_status,
                "bound_commit_sha": record.item.bound_commit_sha,
                "observed_head_sha": observed_head_sha,
            },
            at=now,
            created_at=now,
            updated_at=now,
        )
    )
    await context.event(
        "node." + new_node_status,
        {
            "node_path": record.node_path,
            "reason": None if approved else "approval_rejected",
        },
        now,
        record.node_id,
    )
    return BoundApprovalResolution(
        status=new_status,
        approval_id=record.item.id,
        wait_id=record.wait_id,
        approval_status=new_status,
        node_status=new_node_status,
        bound_commit_sha=record.item.bound_commit_sha,
        observed_head_sha=observed_head_sha,
    )
