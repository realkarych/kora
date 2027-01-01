import asyncio
import json
import math
import re
import ssl
import stat
from collections.abc import Callable
from contextlib import nullcontext
from contextvars import Context
from dataclasses import dataclass, field, replace
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from types import TracebackType
from typing import ClassVar, Literal, Self, TypeVar, cast
from urllib.parse import quote, urlsplit

import certifi
import httpcore
import httpx
from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from pydantic import MISSING, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from pydantic_core import PydanticCustomError

from kora.client.asgi import (
    ASGIApp,
    AsgiResponseIncomplete,
    AsgiResponseLimit,
    EmbeddedClaimApplication,
    InProcessTransport,
)
from kora.client.attempt_trace import (
    TraceArguments,
    decode_trace,
    trace_issue,
)
from kora.client.documents import MAX_DOCUMENT_BYTES, NAMESPACE
from kora.client.errors import (
    NO_CORRELATION,
    ApiError,
    ApiErrorFields,
    CertificateVerificationError,
    ClientError,
    Correlation,
    Failure,
    Outcome,
)
from kora.client.history_admission import HistoryAdmission
from kora.client.network import DirectTransport, UnixDestination
from kora.client.request_uploads import (
    RequestSourceOwner,
    RequestUploadBody,
    RequestUploadStreamIncomplete,
)
from kora.client.run_patches import PatchArguments, decode_patches, patch_issue
from kora.client.validation import ArgumentIssue, PathField, invalid_path_id
from kora.ir.cost import UsageCoverage
from kora.ir.graph_json import ObjectReader, render_deployment_ir
from kora.ir.json import (
    DEFAULT_MAX_DEPTH,
    JsonObject,
    JsonShapeError,
    parse_json_object,
)
from kora.ir.json import JsonValue as JsonValue
from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output,
    structured_output_digest,
)
from kora.models.action_status import (
    ActionsQuery,
    ExternalActionItem,
    ExternalActionPage,
)
from kora.models.artifacts import (
    ARTIFACT_DETAIL_BYTES,
    ARTIFACT_PAGE_BYTES,
    ArtifactCursor,
    ArtifactDetail,
    ArtifactPage,
    LineageDirection,
    LineagePage,
)
from kora.models.attempt_trace import AttemptTraceResponse, TraceCursor, TraceView
from kora.models.candidates import Candidate, CandidateStatus, Revision, StageCandidate
from kora.models.console import (
    CODE_PATTERN,
    LOGIN_LINK_PATH,
    REDEEM_PATH,
    CurrentSessionPage,
    LoginTarget,
    NamespaceName,
    is_loopback_http_origin,
)
from kora.models.errors import HTTP_STATUSES, ApiErrorCode, require_api_error_fields
from kora.models.eval_compare import REPORT_BYTES, EvalCompareRequest, EvalReport
from kora.models.evaluations import (
    EVALUATION_BYTES,
    EvaluationCommand,
    EvaluationReceipt,
    Evaluations,
    PlanId,
    fingerprint,
)
from kora.models.experiments import (
    BlindQueue,
    ExperimentCommand,
    ExperimentReceipt,
    ExperimentView,
    LabelReceipt,
)
from kora.models.graph_topology import GraphTopology
from kora.models.graphs import DeployRequest, DeployResponse
from kora.models.inbox import (
    BoundInboxPage,
    BoundInboxReceipt,
    BoundInboxReview,
    InboxPage,
    InboxReceipt,
    InboxReview,
)
from kora.models.launchable_graphs import (
    GRAPH_RESPONSE_BYTES,
    GraphName,
    LaunchableGraph,
    LaunchableGraphDetails,
    LaunchableGraphs,
    SetDefaultCommand,
    VersionId,
)
from kora.models.live_benchmark import MatrixRequest
from kora.models.personal_inbox import (
    InboxFilter,
    ItemId,
    PersonalInboxItem,
    PersonalInboxPage,
    PersonalInboxQuery,
)
from kora.models.preflight import PreflightResponse
from kora.models.request_uploads import RequestUploadRequest
from kora.models.run_cancellation import (
    CancellationCursor,
    CancellationPreview,
    CancellationReceipt,
    CancelRunRequest,
    ResolutionReceipt,
    ResolveRunRequest,
    SignalReceipt,
    SignalRequest,
)
from kora.models.run_cost import COST_BYTES, RunCostTree
from kora.models.run_events import (
    DEFAULT_LIMIT,
    PAGE_BYTES,
    AttemptIdentity,
    EventCursor,
    EventReason,
    RunEventPage,
    RunIdentity,
)
from kora.models.run_inputs import INPUTS_BYTES, RunInputs
from kora.models.run_list import (
    RUN_LIST_BYTES,
    RunListPage,
    RunListQuery,
    RunStatus,
    TargetKey,
    UtcFilter,
)
from kora.models.run_patches import (
    PATCH_PAGE_BYTES,
    PatchOffset,
    PatchSummary,
    RunPatches,
)
from kora.models.run_result import RESULT_BYTES, RunResult
from kora.models.run_review import (
    HISTORY_BYTES,
    Assess,
    ReviewCommand,
    ReviewReceipt,
    RunReview,
)
from kora.models.runs import AcceptedRun, SkippedRun, StartOutcome, TriggerRequest
from kora.models.schedules import ScheduleCommand, ScheduleResponse
from kora.models.team_admin import (
    AdminAccountCommand,
    AdminIdentitiesCommand,
    AdminMembersCommand,
    AdminTokensCommand,
    GraphAccountState,
    GraphAccountUpdate,
    IdentityCreate,
    IdentityRecord,
    IdentityUpdate,
    MemberList,
    MemberRecord,
    MembershipFlags,
    MembershipRemoved,
    TokenRevoked,
)
from kora.models.webhooks import WebhookCommand, WebhookResponse
from kora.models.worker_claims import (
    WorkerClaimRequest,
    WorkerClaimResponse,
    decoded_claim,
)
from kora.models.worker_history import WorkerHistoryQuery
from kora.models.worker_usage import AcceptedUsageReport, AcceptedUsageRow, UsageReport
from kora.models.workers import RegisteredWorker, WorkerName, WorkerRegistration
from kora.models.worktrees import PRUNE_PATH, PruneRequest, PruneResponse
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics
from kora.protocols.history import (
    MAX_ENVELOPE_BYTES,
    GrantHistoryPage,
    GrantHistorySnapshot,
)
from kora.protocols.inbox import (
    BoundApprovalFilter,
    BoundApprovalItem,
    BoundInboxAnswer,
    InboxAnswer,
)
from kora.protocols.inbox import Key as InboxKey
from kora.protocols.worker_claim_wire import MAX_CLAIM_BYTES
from kora.protocols.worker_heartbeats import (
    HeartbeatResponse,
    PublicationExpectation,
    WorkerHeartbeat,
)

COMPACT_RESPONSE_BYTES: int = 16 * 1024
LOGIN_LINK_RESPONSE_BYTES: int = 1024
OPENAPI_PATH: str = "/api/v1/openapi.json"
OPENAPI_RESPONSE_BYTES: int = 4 * 1024 * 1024
EXPERIMENTS_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/experiments"
EVALUATIONS_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/evals"
CANDIDATES_RESPONSE_BYTES: int = 64 * 1024
CANDIDATES_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/candidates"
GRAPH_DEFAULT_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/default-version"
GRAPH_PREFLIGHT_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/preflight"
GRAPH_VERSIONS_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/versions"
DEPLOY_RESPONSE_BYTES: int = 2 * 1024 * 1024
TRIGGERS_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers"
WEBHOOK_PATH: str = TRIGGERS_PATH + "/webhooks/{trigger_name}"
CRON_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron"
PAUSE_CRON_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron/pause"
RESUME_CRON_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron/resume"
LAUNCHABLE_GRAPHS_PATH: str = "/api/v1/namespaces/{ns}/launchable-graphs"
LAUNCHABLE_GRAPH_PATH: str = "/api/v1/namespaces/{ns}/launchable-graphs/{graph}"
GRAPH_TOPOLOGY_PATH: str = "/api/v1/namespaces/{ns}/launchable-graphs/{graph}/topology"
EVAL_COMPARE_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/evals/compare"
GRAPH_RUNS_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/runs"
RUN_EVENTS_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/events"
CANCEL_PREVIEW_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/cancel-preview"
SIGNAL_RUN_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/signal"
RESOLVE_RUN_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/resolve"
CANCEL_RUN_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/cancel"
CANCEL_CURSOR = TypeAdapter(CancellationCursor)
RUN_REVIEW_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/review"
RUN_COST_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/cost"
ATTEMPT_TRACE_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/attempts/{attempt}/trace"
RUN_PATCHES_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/patches"
RUN_INPUTS_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/inputs"
RUN_RESULT_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/result"
FAILURE_REASON = TypeAdapter(EventReason | None)
INBOX_RESPONSE_BYTES: int = 2 * 1024 * 1024
ROTATION_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/rotation"
STATE_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/state"
PERSONAL_INBOX_PATH: str = "/api/v1/namespaces/{ns}/personal-inbox"
PERSONAL_ACK_PATH: str = "/api/v1/namespaces/{ns}/personal-inbox/{item}/ack"
BOUND_INBOX_PATH: str = "/api/v1/namespaces/{ns}/inbox/bound"
BOUND_REVIEW_PATH: str = "/api/v1/namespaces/{ns}/inbox/bound/{item}"
BOUND_ANSWER_PATH: str = "/api/v1/namespaces/{ns}/inbox/bound/{item}/respond"
RUN_LIST_PATH: str = "/api/v1/namespaces/{ns}/runs"
RUN_ACTIONS_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/actions"
RUN_ARTIFACTS_PATH: str = "/api/v1/namespaces/{ns}/runs/{run}/artifacts"
ARTIFACT_DETAIL_PATH: str = "/api/v1/namespaces/{ns}/artifacts/{art}"
ARTIFACT_LINEAGE_PATH: str = "/api/v1/namespaces/{ns}/artifacts/{art}/lineage"
GRANT_HISTORY_PATH: str = "/api/v1/attempts/{att}/grants"
IDEMPOTENCY_KEY = re.compile(r"[!-~]{1,255}")
USAGE_PATH: str = "/api/v1/attempts/{att}/usage"
USAGE_JSON_BYTES: int = 4 * 1024 * 1024
HEARTBEAT_PATH: str = "/api/v1/attempts/{att}/heartbeat"
HEARTBEAT_JSON_BYTES: int = 4 * 1024 * 1024
OK: frozenset[int] = frozenset({200})
CREATED: frozenset[int] = frozenset({201})
NO_CONTENT: frozenset[int] = frozenset({204})
CREATED_OR_OK: frozenset[int] = frozenset({200, 201})
ADMIN_MEMBERSHIPS_PATH: str = "/api/v1/namespaces/{ns}/memberships"
ADMIN_MEMBERSHIP_PATH: str = "/api/v1/namespaces/{ns}/memberships/{owner_id}"
ADMIN_GRAPH_ACCOUNT_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/account"
ADMIN_IDENTITIES_PATH: str = "/api/v1/admin/identities"
ADMIN_IDENTITY_PATH: str = "/api/v1/admin/identities/{owner_id}"
ADMIN_CREDENTIAL_PATH: str = "/api/v1/admin/tokens/{token_id}"
ADMIN_RESPONSE_BYTES: int = 2 * 1024 * 1024
ULID_KEY: re.Pattern[str] = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
JSON_DEPTH: int = 64
HTTP_LOOPBACK: re.Pattern[str] = re.compile(r"127\.0\.0\.1(?::[0-9]+)?")
TOKEN: re.Pattern[str] = re.compile(r"[a-zA-Z0-9._~+/\-]+=*")
REQUEST_ID: re.Pattern[str] = re.compile(
    r"req_[a-zA-Z0-9_-]{1,252}|[0-9a-f]{32}|" + ULID_KEY.pattern
)
API_STATUSES: dict[str, int] = {
    code.value: status for code, status in HTTP_STATUSES.items()
}
T = TypeVar("T")

COMPONENT: str = CATALOG.register_component("client")
COMPLETED: EventSpec = CATALOG.register(
    EventSpec(
        "client.request.completed",
        COMPONENT,
        Level.DEBUG,
        "an API client request finished",
        {
            "outcome": FieldKind.STRING,
            "code": FieldKind.STRING,
            "status": FieldKind.INTEGER,
        },
    )
)


class OpenAPIInfo(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        strict=True, hide_input_in_errors=True
    )

    title: str = Field(min_length=1)
    version: str = Field(min_length=1)


class OpenAPIFields(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        strict=True, hide_input_in_errors=True
    )

    openapi: str = Field(pattern=r"^3\.[0-9]+\.[0-9]+$")
    info: OpenAPIInfo
    paths: dict[str, object]


def openapi_document(value: JsonObject) -> JsonObject:
    OpenAPIFields.model_validate(value)
    return value


def _check_graph_digest(body: JsonObject, digest: str) -> None:
    ir = render_deployment_ir(body["ir"], MAX_DOCUMENT_BYTES)
    if digest != sha256(ir.encode("ascii")).hexdigest():
        raise ValueError("the response identifies a different graph document")


@dataclass(frozen=True, slots=True)
class GraphPreflight:
    """The installation's assessment of an unpublished graph."""

    response: PreflightResponse
    document: JsonObject


@dataclass(frozen=True, slots=True)
class DeployedGraphVersion:
    """Publication receipt with version ID, digests, reuse flag and warnings."""

    response: DeployResponse
    document: JsonObject


@dataclass(frozen=True, slots=True)
class TriggeredRun:
    """Start receipt for an accepted run or a skipped overlap.

    `replayed` marks a previously accepted start. Its original pending status
    can differ from the current run status.
    """

    response: AcceptedRun | SkippedRun
    document: JsonObject
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class ScheduleResult:
    """Cron schedule with its next fire time and last outcome, if visible."""

    response: ScheduleResponse
    document: JsonObject


@dataclass(frozen=True, slots=True)
class WebhookResult:
    """Named webhook binding and pause state, if visible to the caller."""

    response: WebhookResponse
    document: JsonObject


@dataclass(frozen=True, slots=True)
class StagedCandidate:
    """Registration receipt for a prompt candidate outside the release catalog."""

    response: Candidate
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ExperimentResult:
    """Experiment state, blind label queue or receipt for a submitted action."""

    response: ExperimentView | BlindQueue | ExperimentReceipt | LabelReceipt
    document: JsonObject = field(repr=False)


@dataclass(frozen=True, slots=True)
class EvaluationListing:
    """Recent evaluation plans and the requested report, if selected."""

    response: Evaluations
    document: JsonObject = field(repr=False)


@dataclass(frozen=True, slots=True)
class EvaluationAction:
    """Receipt for a staging evaluation action or release decision."""

    response: EvaluationReceipt
    document: JsonObject = field(repr=False)


@dataclass(frozen=True, slots=True)
class CandidateListing:
    """Graph protection mode, current revision and recent candidate receipts."""

    response: CandidateStatus
    document: JsonObject


@dataclass(frozen=True, slots=True)
class GraphDefault:
    """Default version selected for future unpinned starts."""

    response: LaunchableGraph
    document: JsonObject


@dataclass(frozen=True, slots=True)
class InboxResult:
    """Unbound approval page, review evidence or recorded decision."""

    response: InboxPage | InboxReview | InboxReceipt
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ListedPersonalInbox:
    response: PersonalInboxPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class AcknowledgedPersonalInbox:
    response: PersonalInboxItem
    document: JsonObject


@dataclass(frozen=True, slots=True)
class BoundInboxPageResult:
    """Page of commit-bound approvals matching the requested status."""

    response: BoundInboxPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class BoundInboxReviewResult:
    """Commit and gate evidence with the revision needed to respond."""

    response: BoundInboxReview
    document: JsonObject


@dataclass(frozen=True, slots=True)
class BoundInboxReceiptResult:
    """Recorded decision and resulting node status for the reviewed commit."""

    response: BoundInboxReceipt
    document: JsonObject


@dataclass(frozen=True, slots=True)
class GraphListing:
    """Page of launchable graphs and their current default versions."""

    response: LaunchableGraphs
    document: JsonObject


@dataclass(frozen=True, slots=True)
class GraphState:
    """Durable graph rotation or state snapshot."""

    document: JsonObject


@dataclass(frozen=True, slots=True)
class GraphDetails:
    """Selected release and its parameter schema for preparing a start."""

    response: LaunchableGraphDetails
    document: JsonObject


@dataclass(frozen=True, slots=True)
class GraphMap:
    """Nodes and edges of one release, grouped by root graph and subgraph."""

    response: GraphTopology
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ListedRuns:
    """Page of run summaries with observation time and continuation cursor."""

    response: RunListPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class CurrentSession:
    """Caller identity, session permissions and a page of readable namespaces."""

    response: CurrentSessionPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ListedRunEvents:
    """Page of run history with the pinned release and public event details."""

    response: RunEventPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class RunCancellationPreview:
    """Revision, impact counts and one page of affected node and attempt IDs."""

    response: CancellationPreview
    document: JsonObject


@dataclass(frozen=True, slots=True)
class SignalledRun:
    response: SignalReceipt
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ResolvedRun:
    response: ResolutionReceipt
    document: JsonObject


@dataclass(frozen=True, slots=True)
class CancelledRun:
    """Cancellation receipt with the number of attempts still holding capacity."""

    response: CancellationReceipt
    document: JsonObject


@dataclass(frozen=True, slots=True)
class SavedRunCost:
    """Recorded token totals and cost by node and attempt, including retries."""

    response: RunCostTree
    document: JsonObject


@dataclass(frozen=True, slots=True, repr=False)
class SavedAttemptTrace:
    """One trace view. Narrow `response` by its `view` before reading fields."""

    response: AttemptTraceResponse
    document: JsonObject


@dataclass(frozen=True, slots=True, repr=False)
class PrunedWorktrees:
    response: PruneResponse
    document: JsonObject


@dataclass(frozen=True, slots=True, repr=False)
class SavedRunPatches:
    """Team Git patch metadata or one explicitly requested page of bytes."""

    response: RunPatches
    document: JsonObject


@dataclass(frozen=True, slots=True, repr=False)
class DownloadedRunPatch:
    """Verified bytes for one attempt, including empty patches."""

    summary: PatchSummary
    data: bytes


@dataclass(frozen=True, slots=True, repr=False)
class SavedRunInputs:
    """Pinned release and submitted parameters, omitted when truncated."""

    response: RunInputs
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ReviewResult:
    response: RunReview | ReviewReceipt
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ComparedEvals:
    """Ordered case outcomes and counts for two versions using saved runs."""

    response: EvalReport
    document: JsonObject


@dataclass(frozen=True, slots=True)
class SavedRunResult:
    """Successful run output, producing attempt and reported usage coverage."""

    response: RunResult
    document: JsonObject


@dataclass(frozen=True, slots=True)
class AdminResult:
    """Validated administrative result or confirmation as a JSON `document`."""

    document: JsonObject


@dataclass(frozen=True, slots=True)
class ListedActions:
    """Page of draft change requests and their recorded dispatch status."""

    response: ExternalActionPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ListedArtifacts:
    """Page of published artifact metadata for one run, excluding previews."""

    response: ArtifactPage
    document: JsonObject


@dataclass(frozen=True, slots=True)
class SavedArtifactDetail:
    """Published artifact metadata with a preview when access and limits allow."""

    response: ArtifactDetail
    document: JsonObject


@dataclass(frozen=True, slots=True)
class ListedArtifactLineage:
    """Page of directed links between an artifact and its published peers."""

    response: LineagePage
    document: JsonObject


def _check_bound_target(item: BoundApprovalItem) -> None:
    if item.target_ref is not None and item.target_ref.commit != item.bound_commit_sha:
        raise ValueError("The target does not match the reviewed commit.")


class _InvalidTarget(ApiError):
    def __init__(self, issue: ArgumentIssue) -> None:
        body = issue.envelope()
        code = ApiErrorCode.VALIDATION
        super().__init__(
            HTTP_STATUSES[code], code, body, json.dumps(body).encode(), NO_CORRELATION
        )
        self.message = issue.message

    def __str__(self) -> str:
        return self.message


def validate_target(namespace: str, field: PathField, value: object) -> None:
    if not NAMESPACE.fullmatch(namespace) or (
        isinstance(value, str) and re.search(r"(?:^|/)\.\.(?:/|$)", value)
    ):
        raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
    issue = invalid_path_id(field, value)
    if issue is not None:
        raise _InvalidTarget(issue)


START_OUTCOME: TypeAdapter[AcceptedRun | SkippedRun] = TypeAdapter(StartOutcome)


def registered_worker(value: JsonObject) -> RegisteredWorker:
    return RegisteredWorker.model_validate(
        {key: value[key] for key in RegisteredWorker.model_fields if key in value}
    )


def accepted_usage_report(value: JsonObject) -> AcceptedUsageReport:
    fields: dict[str, object] = {
        key: value[key] for key in AcceptedUsageReport.model_fields if key in value
    }
    rows = value.get("rows")
    if isinstance(rows, list) and len(rows) <= 64:
        fields["rows"] = [
            {key: row[key] for key in AcceptedUsageRow.model_fields if key in row}
            if isinstance(row, dict)
            else row
            for row in rows
        ]
    coverage = value.get("coverage")
    if isinstance(coverage, dict):
        fields["coverage"] = {
            key: coverage[key] for key in UsageCoverage.model_fields if key in coverage
        }
    return AcceptedUsageReport.model_validate(fields)


def heartbeat_response(value: JsonObject) -> HeartbeatResponse:
    fields: dict[str, object] = {
        key: value[key] for key in HeartbeatResponse.model_fields if key in value
    }
    for name, model in (
        ("grant_history", GrantHistorySnapshot),
        ("grant_history_verified", GrantHistorySnapshot),
        ("publication", PublicationExpectation),
    ):
        nested = value.get(name)
        if isinstance(nested, dict):
            fields[name] = {
                key: nested[key] for key in model.model_fields if key in nested
            }
    return HeartbeatResponse.model_validate(fields)


def direct_origin(value: str) -> httpx.URL:
    try:
        if not value.isascii() or any(
            c.isspace() or not c.isprintable() for c in value
        ):
            raise ValueError
        if any(c in value for c in "\\?#"):
            raise ValueError
        parts = urlsplit(value)
        if (
            not parts.hostname
            or "@" in parts.netloc
            or parts.path not in ("", "/")
            or parts.port == 0
            or parts.scheme not in ("http", "https")
            or parts.scheme == "http"
            and not HTTP_LOOPBACK.fullmatch(parts.netloc)
        ):
            raise ValueError
        return httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT) from None


def _certificate_failure(error: BaseException) -> bool:
    for _ in range(8):
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        cause = error.__cause__ or error.__context__
        if cause is None:
            return False
        error = cause
    return False


def verified_context(bundle: Path | None) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        if bundle is not None and not stat.S_ISREG(bundle.stat().st_mode):
            raise OSError
        context.load_verify_locations(
            cafile=bundle if bundle is not None else certifi.where()
        )
    except (OSError, ValueError):
        raise ClientError(Failure.TLS, Outcome.NOT_SENT) from None
    return context


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def reject_constant(_value: str) -> None:
    raise ValueError


async def settle(future: asyncio.Future[T]) -> T:
    interrupted = False
    while True:
        try:
            result = await asyncio.shield(future)
            break
        except asyncio.CancelledError:
            if future.cancelled():
                raise
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError
    return result


@dataclass
class Exchange:
    tls: bool
    scope: CancelScope = field(default_factory=CancelScope)
    handoff: CancelScope = field(default_factory=CancelScope)
    request_id: str | None = None
    status: int | None = None
    tls_failed: bool = False
    sending: bool = False
    source_released: bool = True

    def mark_sending(self) -> None:
        self.sending = True

    def failure(self, reason: Failure) -> ClientError:
        outcome = Outcome.UNKNOWN if self.sending else Outcome.NOT_SENT
        return ClientError(reason, outcome, Correlation(self.request_id))

    async def observe(self, event: str, values: dict[str, object]) -> None:
        match event:
            case (
                "connection.connect_tcp.complete"
                | "connection.connect_unix_socket.complete"
            ) if not self.tls:
                self.handoff.shield = True
            case "connection.start_tls.complete":
                self.handoff.shield = True
            case "connection.start_tls.failed":
                self.tls_failed = True
            case "http11.send_request_headers.started":
                self.handoff.shield = False
                await checkpoint_if_cancelled()
                self.sending = True
            case _:
                pass
        if event.endswith((".complete", ".failed")):
            values.clear()


class KoraClient:
    """Async client for one Kora API origin and bearer token.

    Use `async with KoraClient(origin, token) as client` to close connections
    on exit. Await each operation. For results with both fields, `response`
    is the validated model and `document` is the JSON object.

    Pass an HTTPS origin without a path or HTTP on 127.0.0.1. Supply the token
    without the Bearer prefix. A custom `ca_bundle` replaces the default trust
    roots. Leave `proxy` unset. For an in-process `asgi_app`, use exactly
    `http://127.0.0.1` and omit `ca_bundle`.

    `request_timeout` is a positive finite deadline in seconds per request.
    The default is 15 seconds, or 40 for loopback 127.0.0.1 assessments
    (HTTP or HTTPS) that allow judging. Those assessments also cap explicit
    timeouts at 40. Remote HTTPS origins keep 15 seconds.
    `max_connections` caps concurrent connections and must be positive. Pass
    `diagnostics` to record request outcomes.

    An `ApiError` describes a structured rejection. A `ClientError` can mean
    a write succeeded but its response was lost. No request is retried
    automatically.
    """

    def __init__(
        self,
        origin: str,
        token: str,
        *,
        request_timeout: float | MISSING = MISSING,
        max_connections: int = 10,
        ca_bundle: Path | None = None,
        proxy: str | None = None,
        diagnostics: ProcessDiagnostics | None = None,
        asgi_app: ASGIApp | None = None,
        _unix: UnixDestination | None = None,
        _check_connection: Callable[[], None] | None = None,
    ) -> None:
        if proxy is not None:
            raise ClientError(Failure.PROXY_POLICY, Outcome.NOT_SENT)
        self._origin = direct_origin(origin)
        self._http_console_origin = origin if is_loopback_http_origin(origin) else None
        if not TOKEN.fullmatch(token):
            raise ValueError("A valid bearer token is required.")
        if request_timeout is not MISSING and (
            not math.isfinite(request_timeout) or request_timeout <= 0
        ):
            raise ValueError("The request timeout must be positive and finite.")
        if type(max_connections) is not int or max_connections <= 0:
            raise ValueError("The connection limit must be a positive integer.")
        self._token = token
        self._timeout = 15.0 if request_timeout is MISSING else request_timeout
        self._assessment_timeout = (
            40.0 if request_timeout is MISSING else min(request_timeout, 40.0)
        )
        self._logger = (
            diagnostics.logger(COMPONENT) if diagnostics is not None else None
        )
        if asgi_app is not None and (
            origin != "http://127.0.0.1" or ca_bundle is not None
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        if _unix is not None:
            if (
                origin != "http://127.0.0.1"
                or asgi_app is not None
                or ca_bundle is not None
            ):
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            self._transport: DirectTransport | InProcessTransport = DirectTransport(
                None, 1, _unix
            )
        else:
            self._transport = (
                DirectTransport(
                    verified_context(ca_bundle),
                    max_connections,
                    check_connection=_check_connection,
                )
                if asgi_app is None
                else InProcessTransport(asgi_app, max_connections)
            )
        self._embedded = (
            asgi_app if isinstance(asgi_app, EmbeddedClaimApplication) else None
        )
        self._private = _unix is not None or self._embedded is not None
        self._active: dict[asyncio.Task[object], CancelScope] = {}
        self._upload: RequestSourceOwner | None = None
        self._history_admission = HistoryAdmission(max_connections)
        self._closing: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Cancel active requests, wait for cleanup and close the connection pool.

        Repeated calls await the same shutdown. Closing the client does not
        cancel runs already accepted by Kora.
        """
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        await settle(self._closing)

    async def _close(self) -> None:
        active = tuple(self._active.items())
        for _, scope in active:
            scope.cancel()
        await asyncio.gather(*(task for task, _ in active), return_exceptions=True)
        await self._transport.aclose()

    async def openapi(self) -> JsonObject:
        """Fetch this installation's authenticated OpenAPI document (up to 4 MiB)."""
        return await self._request_json(
            "GET", OPENAPI_PATH, openapi_document, response_limit=OPENAPI_RESPONSE_BYTES
        )

    async def preflight(
        self, namespace: NamespaceName, request: DeployRequest
    ) -> GraphPreflight:
        """Check a compiled definition without publishing it or starting a run.

        The assessment is a snapshot. It grants no access and reserves no worker.
        """
        body = request.model_dump(mode="json")

        def decode(value: JsonObject) -> GraphPreflight:
            response = PreflightResponse.model_validate(value)
            _check_graph_digest(body, response.ir_digest)
            return GraphPreflight(response, value)

        return await self._request_json(
            "POST",
            GRAPH_PREFLIGHT_PATH.format(
                ns=quote(namespace, safe=""), graph=quote(request.graph, safe="")
            ),
            decode,
            response_limit=DEPLOY_RESPONSE_BYTES,
            body=body,
        )

    async def deploy(
        self, namespace: NamespaceName, request: DeployRequest
    ) -> DeployedGraphVersion:
        """Publish a compiled graph in the namespace or reuse an existing release.

        Supply the graph name, compiled IR and empty resources in `request`.
        A new release becomes the default for unpinned starts. Reuse leaves
        the current default unchanged. The request limit is 4 MiB.
        """
        body = request.model_dump(mode="json")

        def decode(value: JsonObject) -> DeployedGraphVersion:
            response = DeployResponse.model_validate(value)
            _check_graph_digest(body, response.ir_digest)
            return DeployedGraphVersion(response, value)

        return await self._request_json(
            "POST",
            GRAPH_VERSIONS_PATH.format(
                ns=quote(namespace, safe=""), graph=quote(request.graph, safe="")
            ),
            decode,
            response_limit=DEPLOY_RESPONSE_BYTES,
            body=body,
            success=CREATED_OR_OK,
        )

    async def stage_candidate(
        self,
        namespace: NamespaceName,
        request: DeployRequest,
        *,
        expected_revision: Revision,
    ) -> StagedCandidate:
        """Register a prompt-only change for a protected graph without publishing it.

        Pass the revision returned by `candidates` as `expected_revision`.
        The request and canonical graph must each fit within 128 KiB.
        """
        if not NAMESPACE.fullmatch(namespace):
            raise ValueError("invalid namespace")
        body = StageCandidate.model_validate(
            request.model_dump(mode="json") | {"expected_revision": expected_revision}
        ).model_dump(mode="json")

        def decode(value: JsonObject) -> StagedCandidate:
            response = Candidate.model_validate(value)
            ir = render_deployment_ir(body["ir"], MAX_DOCUMENT_BYTES)
            if (
                response.graph != request.graph
                or response.registered_revision > expected_revision
                or response.ir_digest != sha256(ir.encode("ascii")).hexdigest()
            ):
                raise ValueError("The receipt identifies a different candidate.")
            return StagedCandidate(response, value)

        return await self._request_json(
            "POST",
            CANDIDATES_PATH.format(ns=namespace, graph=request.graph),
            decode,
            body=body,
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def experiments(
        self, namespace: NamespaceName, graph: GraphName, *, labels: bool = False
    ) -> ExperimentResult:
        """Read the graph's recorded staging experiment.

        Set `labels=True` to fetch the blind labeling queue instead of the
        experiment view.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> ExperimentResult:
            if labels:
                return ExperimentResult(BlindQueue.model_validate(value), value)
            view = ExperimentView.model_validate(value)
            if view.series and (
                view.digest != fingerprint(view.series)
                or view.plan_id != view.series.plan_id
            ):
                raise ValueError("Inconsistent experiment binding")
            return ExperimentResult(view, value)

        return await self._request_json(
            "GET",
            EXPERIMENTS_PATH.format(ns=namespace, graph=graph),
            decode,
            query=(("queue", "labels"),) if labels else (),
            response_limit=EVALUATION_BYTES,
        )

    async def experiment_action(
        self, namespace: NamespaceName, graph: GraphName, command: ExperimentCommand
    ) -> ExperimentResult:
        """Apply a staging experiment command and return its receipt.

        Use a fresh key per action. Repeat the identical command to recover
        a lost receipt. A label requires the blind item's current revision.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> ExperimentResult:
            if command.action == "label":
                saved = LabelReceipt.model_validate(value)
                if (
                    saved.item != command.item
                    or command.revision is None
                    or saved.revision != command.revision + 1
                ):
                    raise ValueError("Inconsistent label receipt")
                return ExperimentResult(saved, value)
            receipt = ExperimentReceipt.model_validate(value)
            if (
                receipt.action != command.action
                or receipt.plan_id != command.plan_id
                or command.action != "authorize"
                and receipt.digest != command.digest
                or command.source
                and receipt.source_digest != fingerprint(command.source)
            ):
                raise ValueError("Inconsistent experiment receipt")
            return ExperimentResult(receipt, value)

        return await self._request_json(
            "POST",
            EXPERIMENTS_PATH.format(ns=namespace, graph=graph),
            decode,
            body=command.model_dump(mode="json", exclude_none=True),
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def evaluations(
        self, namespace: NamespaceName, graph: GraphName, *, plan: PlanId | None = None
    ) -> EvaluationListing:
        """List recent paired evaluations for this graph.

        Pass an `ev_` plan ID as `plan` to include its report.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        if plan is not None:
            TypeAdapter(PlanId).validate_python(plan)

        def decode(value: JsonObject) -> EvaluationListing:
            status = Evaluations.model_validate(value)
            report = status.report
            if (
                (report.plan.id if report else None) != plan
                or (
                    report
                    and (
                        not status.can_read
                        or report.plan.namespace != namespace
                        or report.plan.candidate.graph != graph
                        or any(
                            row.plan_digest != fingerprint(report.plan)
                            for row in status.items
                            if row.plan_id == plan
                        )
                    )
                )
                or any(a.number <= b.number for a, b in pairwise(status.items))
            ):
                raise ValueError("The evaluation history is inconsistent.")
            return EvaluationListing(status, value)

        return await self._request_json(
            "GET",
            EVALUATIONS_PATH.format(ns=namespace, graph=graph),
            decode,
            query=(("plan", plan),) if plan else (),
            response_limit=EVALUATION_BYTES,
        )

    async def evaluation_action(
        self, namespace: NamespaceName, graph: GraphName, command: EvaluationCommand
    ) -> EvaluationAction:
        """Apply a paired evaluation or release command and return its receipt.

        A release or rollback can change the graph default. Use the current
        plan and report digests when required. Reuse the identical command
        and key to recover a lost receipt.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> EvaluationAction:
            receipt = EvaluationReceipt.model_validate(value)
            if (
                receipt.action != command.action
                or (command.plan_id and receipt.plan_id != command.plan_id)
                or (command.plan_digest and receipt.plan_digest != command.plan_digest)
                or receipt.report_digest != command.report_digest
                or receipt.reason != command.reason
            ):
                raise ValueError("The receipt identifies a different evaluation.")
            return EvaluationAction(receipt, value)

        return await self._request_json(
            "POST",
            EVALUATIONS_PATH.format(ns=namespace, graph=graph),
            decode,
            body=command.model_dump(mode="json", exclude_none=True),
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def candidates(
        self, namespace: NamespaceName, graph: GraphName
    ) -> CandidateListing:
        """Read graph protection, staging rights and up to 32 recent candidates.

        Use `response.revision` for the next `stage_candidate` call.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ValueError("invalid namespace or graph")

        def decode(value: JsonObject) -> CandidateListing:
            status = CandidateStatus.model_validate(value)
            rows = status.candidates
            if (
                status.graph != graph
                or any(
                    row.graph != graph or row.registered_revision > status.revision
                    for row in rows
                )
                or any(a.number <= b.number for a, b in pairwise(rows))
                or len({row.candidate_id for row in rows}) != len(rows)
            ):
                raise ValueError("The candidate history is inconsistent.")
            return CandidateListing(status, value)

        return await self._request_json(
            "GET",
            CANDIDATES_PATH.format(ns=namespace, graph=graph),
            decode,
            response_limit=CANDIDATES_RESPONSE_BYTES,
        )

    async def set_default(self, command: SetDefaultCommand) -> GraphDefault:
        """Select an active release for future unpinned starts.

        Set `command.expected_graph_version` to the current default ID and
        `command.graph_version` to the desired ID. After a conflict or lost
        response, check the default again before resubmitting.
        """

        def decode(value: JsonObject) -> GraphDefault:
            response = LaunchableGraph.model_validate(value)
            if (
                response.graph != command.graph
                or response.graph_version_id != command.graph_version
            ):
                raise ValueError("The response identifies a different graph version.")
            return GraphDefault(response, value)

        return await self._request_json(
            "PUT",
            GRAPH_DEFAULT_PATH.format(ns=command.namespace, graph=command.graph),
            decode,
            response_limit=COMPACT_RESPONSE_BYTES,
            body=command.model_dump(mode="json", exclude={"namespace", "graph"}),
        )

    async def inbox(
        self,
        namespace: NamespaceName,
        item: InboxKey | None = None,
        *,
        cursor: InboxKey | None = None,
        answer: InboxAnswer | None = None,
    ) -> InboxResult:
        """List, inspect or answer unbound approval requests in a namespace.

        Omit `item` to list up to 25 requests, continuing with `cursor`.
        Pass an item ID alone to review its result and cost. Add `answer`
        with that review's revision to record a decision and finish the run.
        A repeated answer conflicts.
        """
        if not NAMESPACE.fullmatch(namespace) or (
            (item is not None and cursor is not None)
            or (item is None and answer is not None)
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        for key in (cursor, item):
            if key is not None and not re.fullmatch(
                r"[0-7][0-9A-HJKMNP-TV-Z]{25}", key
            ):
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        path = f"/api/v1/namespaces/{namespace}/inbox"
        if item is not None:
            path += "/" + item

        def decode(value: JsonObject) -> InboxResult:
            if item is None:
                page = InboxPage.model_validate(value)
                previous = cursor
                for row in page.items:
                    if previous is not None and row.id <= previous:
                        raise ValueError("The inbox page is out of order.")
                    previous = row.id
                if page.next_cursor is not None and (
                    (cursor is not None and page.next_cursor <= cursor)
                    or (page.items and page.next_cursor < page.items[-1].id)
                ):
                    raise ValueError("Invalid inbox page boundary.")
                return InboxResult(page, value)
            if answer is None:
                review = InboxReview.model_validate(value)
                try:
                    output = parse_structured_output(dict(review.result.output))
                    digest = structured_output_digest(output)
                except StructuredOutputValidationError:
                    raise ValueError("invalid review output") from None
                if (
                    review.item.id != item
                    or review.item.revision() != review.revision
                    or review.result.run_id != review.item.run_id
                    or review.result.graph_version_id != review.item.graph_version_id
                    or review.result.attempt_id != "att_" + review.item.attempt_id
                    or review.result.node_path != review.item.agent
                    or digest != review.item.result_digest
                    or sha256(review.cost.model_dump_json().encode()).hexdigest()
                    != review.item.cost_digest
                ):
                    raise ValueError("mismatched review")
                return InboxResult(review, value)
            receipt = InboxReceipt.model_validate(value)
            if (
                receipt.id != item
                or receipt.decision != answer.decision
                or (receipt.run_status == "succeeded") != (answer.decision == "approve")
            ):
                raise ValueError("mismatched decision")
            return InboxResult(receipt, value)

        return await self._request_json(
            "GET" if answer is None else "POST",
            path if answer is None else path + "/respond",
            decode,
            response_limit=INBOX_RESPONSE_BYTES,
            query=() if cursor is None else (("cursor", cursor),),
            body=None if answer is None else answer.model_dump(mode="json"),
        )

    async def list_personal_inbox(
        self,
        namespace: NamespaceName,
        *,
        status: InboxFilter = "all",
        limit: int = 50,
        cursor: EventCursor | None = None,
    ) -> ListedPersonalInbox:
        """List Personal publication notifications newest first."""
        try:
            PersonalInboxQuery(status=status, limit=limit, cursor=cursor)
        except ValueError:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT) from None
        if not NAMESPACE.fullmatch(namespace):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        query = [("status", status), ("limit", str(limit))]
        if cursor is not None:
            query.append(("cursor", cursor))

        def decode(value: JsonObject) -> ListedPersonalInbox:
            page = PersonalInboxPage.model_validate(value)
            ids = [item.item_id for item in page.items]
            if (
                len(ids) > limit
                or ids != sorted(set(ids), reverse=True)
                or any(status != "all" and item.status != status for item in page.items)
                or page.next_cursor is not None
                and (len(ids) != limit or page.next_cursor == cursor)
            ):
                raise ValueError("Invalid personal inbox page.")
            return ListedPersonalInbox(page, value)

        return await self._request_json(
            "GET",
            PERSONAL_INBOX_PATH.format(ns=namespace),
            decode,
            response_limit=INBOX_RESPONSE_BYTES,
            query=tuple(query),
        )

    async def ack_personal_inbox(
        self, namespace: NamespaceName, item: ItemId
    ) -> AcknowledgedPersonalInbox:
        """Mark one Personal Inbox item read idempotently."""
        if not NAMESPACE.fullmatch(namespace) or not re.fullmatch(
            r"pinb_[0-7][0-9A-HJKMNP-TV-Z]{25}", item
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> AcknowledgedPersonalInbox:
            result = PersonalInboxItem.model_validate(value)
            if result.status != "read" or result.item_id != item:
                raise ValueError("Invalid acknowledgement.")
            return AcknowledgedPersonalInbox(result, value)

        return await self._request_json(
            "POST",
            PERSONAL_ACK_PATH.format(ns=namespace, item=item),
            decode,
            response_limit=INBOX_RESPONSE_BYTES,
        )

    async def list_bound_inbox(
        self,
        namespace: NamespaceName,
        *,
        cursor: InboxKey | None = None,
        status: BoundApprovalFilter | None = None,
    ) -> BoundInboxPageResult:
        """List up to 25 commit-bound approvals, pending by default.

        Choose `status=BoundApprovalFilters.ALL` for every state. Pass
        `response.next_cursor` as `cursor` with the same filter to continue.
        """
        if not NAMESPACE.fullmatch(namespace):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        if cursor is not None and not re.fullmatch(
            r"[0-7][0-9A-HJKMNP-TV-Z]{25}", cursor
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        query: list[tuple[str, str]] = []
        if cursor is not None:
            query.append(("cursor", cursor))
        if status is not None:
            if status not in (
                "pending",
                "approved",
                "rejected",
                "expired",
                "invalidated",
                "all",
            ):
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            query.append(("status", status))

        def decode(value: JsonObject) -> BoundInboxPageResult:
            page = BoundInboxPage.model_validate(value)
            selected = "pending" if status is None else status
            previous = cursor
            for item in page.items:
                _check_bound_target(item)
                if (selected != "all" and item.status != selected) or (
                    previous is not None and item.id <= previous
                ):
                    raise ValueError("The approval page does not match the query.")
                previous = item.id
            if page.next_cursor is not None and (
                not page.items or page.next_cursor != previous
            ):
                raise ValueError("Invalid approval page boundary.")
            return BoundInboxPageResult(page, value)

        return await self._request_json(
            "GET",
            BOUND_INBOX_PATH.format(ns=namespace),
            decode,
            response_limit=INBOX_RESPONSE_BYTES,
            query=tuple(query),
        )

    async def get_bound_inbox_item(
        self, namespace: NamespaceName, item: InboxKey
    ) -> BoundInboxReviewResult:
        """Read a commit-bound review by item ID.

        Check the target, commit and gate digests before using the returned
        revision to answer.
        """
        if not NAMESPACE.fullmatch(namespace) or not re.fullmatch(
            r"[0-7][0-9A-HJKMNP-TV-Z]{25}", item
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> BoundInboxReviewResult:
            review = BoundInboxReview.model_validate(value)
            _check_bound_target(review.item)
            digest = (
                None
                if review.cost is None
                else sha256(review.cost.model_dump_json().encode()).hexdigest()
            )
            if (
                review.item.id != item
                or review.item.revision() != review.revision
                or review.item.cost_digest != digest
            ):
                raise ValueError("mismatched bound review")
            return BoundInboxReviewResult(review, value)

        return await self._request_json(
            "GET",
            BOUND_REVIEW_PATH.format(ns=namespace, item=item),
            decode,
            response_limit=INBOX_RESPONSE_BYTES,
        )

    async def respond_bound_inbox(
        self, namespace: NamespaceName, item: InboxKey, answer: BoundInboxAnswer
    ) -> BoundInboxReceiptResult:
        """Record a decision against the exact reviewed revision of a commit.

        A moved or missing target can invalidate the approval and return 409.
        Approval alone does not publish the change.
        """
        if not NAMESPACE.fullmatch(namespace) or not re.fullmatch(
            r"[0-7][0-9A-HJKMNP-TV-Z]{25}", item
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> BoundInboxReceiptResult:
            receipt = BoundInboxReceipt.model_validate(value)
            if (
                receipt.id != item
                or receipt.decision != answer.decision
                or receipt.observed_head_sha not in (None, receipt.bound_commit_sha)
                or (receipt.status == "approved") != (answer.decision == "approve")
                or (receipt.node_status == "succeeded")
                != (answer.decision == "approve")
            ):
                raise ValueError("mismatched bound decision")
            return BoundInboxReceiptResult(receipt, value)

        return await self._request_json(
            "POST",
            BOUND_ANSWER_PATH.format(ns=namespace, item=item),
            decode,
            response_limit=INBOX_RESPONSE_BYTES,
            body=answer.model_dump(mode="json"),
        )

    async def list_launchable_graphs(
        self,
        namespace: NamespaceName,
        *,
        limit: str | None = None,
        cursor: EventCursor | None = None,
    ) -> GraphListing:
        """List default releases by graph name in the namespace.

        Pass `limit` as a decimal string from 1 to 100 (default 100) and
        `response.next_cursor` as `cursor` for the next page.
        """
        if not NAMESPACE.fullmatch(namespace):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> GraphListing:
            page = LaunchableGraphs.model_validate(value)
            if cursor is not None and page.next_cursor == cursor:
                raise ValueError("the graph page repeats the requested cursor")
            if (
                limit is not None
                and re.fullmatch(r"[1-9][0-9]?|100", limit)
                and len(page.items) > int(limit)
            ):
                raise ValueError("the graph page exceeds the requested limit")
            if any(a.graph >= b.graph for a, b in pairwise(page.items)):
                raise ValueError("graph names must be strictly increasing")
            if len({item.graph_version_id for item in page.items}) != len(page.items):
                raise ValueError("the graph page repeats a version ID")
            return GraphListing(page, value)

        values = (("limit", limit), ("cursor", cursor))
        return await self._request_json(
            "GET",
            LAUNCHABLE_GRAPHS_PATH.format(ns=namespace),
            decode,
            response_limit=GRAPH_RESPONSE_BYTES,
            query=tuple((key, value) for key, value in values if value is not None),
        )

    async def get_rotation(
        self, namespace: NamespaceName, graph: GraphName
    ) -> GraphState:
        """Read a graph's current rotation cursor and next scheduled target."""
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> GraphState:
            if value.get("graph") != graph:
                raise ValueError("The graph identity did not match.")
            return GraphState(value)

        return await self._request_json(
            "GET",
            ROTATION_PATH.format(ns=namespace, graph=graph),
            decode,
            response_limit=GRAPH_RESPONSE_BYTES,
        )

    async def get_graph_state(
        self, namespace: NamespaceName, graph: GraphName
    ) -> GraphState:
        """Read a graph's durable state entries across accepted runs."""
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> GraphState:
            if value.get("graph") != graph:
                raise ValueError("The graph identity did not match.")
            return GraphState(value)

        return await self._request_json(
            "GET",
            STATE_PATH.format(ns=namespace, graph=graph),
            decode,
            response_limit=GRAPH_RESPONSE_BYTES,
        )

    async def get_launchable_graph(
        self,
        namespace: NamespaceName,
        graph: GraphName,
        *,
        graph_version: VersionId | None = None,
    ) -> GraphDetails:
        """Read a graph's default release and input schema.

        Pass a `gv_` ID as `graph_version` to inspect that specific release,
        including a retired one. Only active releases can start new runs.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> GraphDetails:
            details = LaunchableGraphDetails.model_validate(value)
            if details.graph != graph:
                raise ValueError("the response identifies a different graph")
            if graph_version is not None and details.graph_version_id != graph_version:
                raise ValueError("the response identifies a different version")
            return GraphDetails(details, value)

        return await self._request_json(
            "GET",
            LAUNCHABLE_GRAPH_PATH.format(ns=namespace, graph=graph),
            decode,
            query=() if graph_version is None else (("graph_version", graph_version),),
            response_limit=GRAPH_RESPONSE_BYTES,
        )

    async def get_graph_topology(
        self, namespace: NamespaceName, graph: GraphName, *, graph_version: VersionId
    ) -> GraphMap:
        """Read the nodes and edges of a specific graph release.

        Use the `gv_` ID pinned by the run to inspect its original topology.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> GraphMap:
            topology = GraphTopology.model_validate(value)
            if topology.graph != graph or topology.graph_version_id != graph_version:
                raise ValueError("The topology identifies a different graph release.")
            return GraphMap(topology, value)

        return await self._request_json(
            "GET",
            GRAPH_TOPOLOGY_PATH.format(ns=namespace, graph=graph),
            decode,
            query=(("graph_version", graph_version),),
            response_limit=GRAPH_RESPONSE_BYTES,
        )

    async def webhook(self, command: WebhookCommand) -> WebhookResult:
        """Show, set, pause or resume a named webhook binding.

        Setting it updates the initiating identity while preserving existing
        receipts and pause state. Provision the signing key separately.
        Pausing blocks deliveries and retries while accepted runs continue.
        """
        if not all(
            NAMESPACE.fullmatch(name)
            for name in (command.namespace, command.graph, command.trigger_name)
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> WebhookResult:
            response = WebhookResponse.model_validate(value)
            if response.items:
                item = response.items[0]
                if item.name != command.trigger_name:
                    raise ValueError("The response identifies a different webhook.")
                if command.action in ("pause", "resume") and item.paused != (
                    command.action == "pause"
                ):
                    raise ValueError("The webhook state contradicts the action.")
            return WebhookResult(response, value)

        path = WEBHOOK_PATH.format(
            ns=command.namespace, graph=command.graph, trigger_name=command.trigger_name
        )
        if command.action == "show":
            path += "/status"
            method = "GET"
        elif command.action in ("pause", "resume"):
            path += "/" + command.action
            method = "POST"
        elif command.action == "set":
            method = "PUT"
        else:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        return await self._request_json(
            method, path, decode, response_limit=COMPACT_RESPONSE_BYTES
        )

    async def schedule(self, command: ScheduleCommand) -> ScheduleResult:
        """Show, set, pause or resume the graph's cron schedule.

        For `set`, supply a version ID, cron expression, IANA zone,
        optional misfire settings and fixed parameters. Updating a paused
        schedule keeps it paused. Later deployments leave the pinned version unchanged.
        """
        if not all(
            NAMESPACE.fullmatch(name) for name in (command.namespace, command.graph)
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> ScheduleResult:
            response = ScheduleResponse.model_validate(value)
            if response.items:
                item = response.items[0]
                if item.paused != (item.next_fire_at is None):
                    raise ValueError(
                        "The schedule state contradicts its next occurrence."
                    )
                if command.action in ("pause", "resume") and item.paused != (
                    command.action == "pause"
                ):
                    raise ValueError("The schedule state contradicts the action.")
                if command.action == "set" and (
                    item.graph_version != command.graph_version
                    or item.cron != command.cron
                    or item.misfire != command.misfire
                    or item.misfire_grace_seconds != command.misfire_grace_seconds
                    or item.timezone != command.timezone
                ):
                    raise ValueError(
                        "The schedule does not match the requested settings."
                    )
            return ScheduleResult(response, value)

        ns, graph = command.namespace, command.graph
        if command.action == "show":
            return await self._request_json(
                "GET",
                TRIGGERS_PATH.format(ns=ns, graph=graph),
                decode,
                response_limit=COMPACT_RESPONSE_BYTES,
            )
        if command.action == "set":
            return await self._request_json(
                "PUT",
                CRON_PATH.format(ns=ns, graph=graph),
                decode,
                response_limit=COMPACT_RESPONSE_BYTES,
                body=command.body().model_dump(mode="json"),
            )
        if command.action == "pause":
            path = PAUSE_CRON_PATH
        elif command.action == "resume":
            path = RESUME_CRON_PATH
        else:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        return await self._request_json(
            "POST",
            path.format(ns=ns, graph=graph),
            decode,
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def trigger(
        self,
        namespace: NamespaceName,
        graph: GraphName,
        request: TriggerRequest,
        idempotency_key: str | None = None,
    ) -> TriggeredRun:
        """Request a run and return its start receipt without waiting for completion.

        Set `request.graph_version` to pin a release or omit it to use the
        default. Choose a fresh `idempotency_key` of 1–255 visible ASCII
        characters per start. Replay the same key and arguments to recover
        a receipt. Without a key, retrying can create another run.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> TriggeredRun:
            response = START_OUTCOME.validate_python(value)
            if (
                isinstance(response, AcceptedRun)
                and request.graph_version is not None
                and response.graph_version_id != request.graph_version
            ):
                raise ValueError("the response identifies a different graph version")
            return TriggeredRun(response, value)

        return await self._request_json(
            "POST",
            GRAPH_RUNS_PATH.format(
                ns=quote(namespace, safe=""), graph=quote(graph, safe="")
            ),
            decode,
            response_limit=DEPLOY_RESPONSE_BYTES,
            body=request.model_dump(mode="json", exclude_none=True),
            success=CREATED_OR_OK,
            headers=()
            if idempotency_key is None
            else (("Idempotency-Key", idempotency_key),),
        )

    async def register_worker(
        self, registration: WorkerRegistration
    ) -> RegisteredWorker:
        """Register a worker process, execution domain and available capacity.

        Use the returned worker ID and incarnation for subsequent claims.
        """
        body = parse_json_object(registration.model_dump(mode="json"))
        return await self._request_json(
            "POST",
            "/api/v1/workers",
            registered_worker,
            response_limit=COMPACT_RESPONSE_BYTES,
            body=body,
        )

    async def issue_console_login_link(self, selection: LoginTarget) -> str:
        """Create a single-use console URL for the selected run or session.

        Requires a 127.0.0.1 origin with an explicit port for HTTP. Treat
        the returned URL as a secret until redeemed.
        """
        path = REDEEM_PATH.format(code="")
        if self._http_console_origin is not None:
            prefix = self._http_console_origin + path
        elif self._origin.scheme == "https" and self._origin.host == "127.0.0.1":
            prefix = str(self._origin.copy_with(path=path))
        else:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def read(value: JsonObject) -> str:
            url = value.get("url")
            if (
                not isinstance(url, str)
                or not url.startswith(prefix)
                or re.fullmatch(CODE_PATTERN, url[len(prefix) :]) is None
            ):
                raise ValueError("The login link is invalid.")
            return url

        return await self._request_json(
            "POST",
            LOGIN_LINK_PATH,
            read,
            response_limit=LOGIN_LINK_RESPONSE_BYTES,
            body=selection.model_dump(mode="json"),
            success=CREATED,
        )

    async def list_runs(
        self,
        namespace: NamespaceName,
        *,
        graph: GraphName | None = None,
        target: TargetKey | None = None,
        status: RunStatus | None = None,
        since: UtcFilter | None = None,
        until: UtcFilter | None = None,
        limit: str | int | None = None,
        cursor: EventCursor | None = None,
    ) -> ListedRuns:
        """List runs newest first, breaking ties by descending run ID.

        Filter by graph name, exact target key or status. For example,
        `status=RunStatuses.RUNNING` selects running jobs. Use UTC timestamps
        such as `2026-01-01T00:00:00Z` for inclusive `since` and exclusive
        `until`. Pass `limit` as an integer or decimal string from 1 to 100
        (default 50). Continue with `response.next_cursor` and the same filters.
        """
        if not NAMESPACE.fullmatch(namespace):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        filters = {
            "graph": graph,
            "target": target,
            "status": status,
            "since": since,
            "until": until,
            "cursor": cursor,
        }
        values = {key: value for key, value in filters.items() if value is not None}
        try:
            if limit is not None:
                values["limit"] = str(limit)
            query = RunListQuery.from_parameters(values)
        except ValueError:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT) from None

        def decode(value: JsonObject) -> ListedRuns:
            page = RunListPage.model_validate(value)
            if len(page.items) > query.limit or (
                page.next_cursor is not None
                and (len(page.items) < query.limit or page.next_cursor == cursor)
            ):
                raise ValueError("Invalid run page boundary.")
            if len({row.run_id for row in page.items}) != len(page.items) or any(
                (a.created_at, a.run_id) <= (b.created_at, b.run_id)
                for a, b in pairwise(page.items)
            ):
                raise ValueError("Invalid run page order.")
            start, end = query.start, query.end
            if any(
                (graph is not None and item.graph != graph)
                or (target is not None and item.target_key != target)
                or (status is not None and item.status != status)
                or (start is not None and item.created_at < start)
                or (end is not None and item.created_at >= end)
                for item in page.items
            ):
                raise ValueError("The run page does not match the request.")
            return ListedRuns(page, value)

        return await self._request_json(
            "GET",
            RUN_LIST_PATH.format(ns=namespace),
            decode,
            response_limit=RUN_LIST_BYTES,
            query=tuple(values.items()),
        )

    async def preview_run_cancellation(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        *,
        cursor: CancellationCursor | None = None,
    ) -> RunCancellationPreview:
        """Inspect cancellation impact without changing the run.

        Each page lists up to 50 affected IDs. Pass `response.next_cursor`
        as `cursor` to continue. Use the reviewed revision in `cancel_run`.
        """
        validate_target(namespace, "run_id", run_id)
        if cursor is not None:
            try:
                CANCEL_CURSOR.validate_python(cursor)
            except ValidationError:
                raise ClientError(
                    Failure.DESTINATION_POLICY, Outcome.NOT_SENT
                ) from None

        def decode(value: JsonObject) -> RunCancellationPreview:
            response = CancellationPreview.model_validate(value)
            position = (
                f"{response.revision}.{response.offset}" if response.offset else None
            )
            if response.run_id != run_id or cursor != position:
                raise ValueError("the cancellation preview identifies a different page")
            return RunCancellationPreview(response, value)

        return await self._request_json(
            "GET",
            CANCEL_PREVIEW_PATH.format(ns=namespace, run=run_id),
            decode,
            query=() if cursor is None else (("cursor", cursor),),
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def signal_run(
        self, namespace: NamespaceName, run_id: RunIdentity, request: SignalRequest
    ) -> SignalledRun:
        """Deliver an operator event to an open Personal wait."""
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> SignalledRun:
            response = SignalReceipt.model_validate(value)
            if (response.run_id, response.node, response.event) != (
                run_id,
                request.node,
                request.event,
            ):
                raise ValueError("the response identifies a different wait")
            return SignalledRun(response, value)

        return await self._request_json(
            "POST",
            SIGNAL_RUN_PATH.format(ns=namespace, run=run_id),
            decode,
            body=request.model_dump(mode="json"),
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def resolve_run(
        self, namespace: NamespaceName, run_id: RunIdentity, request: ResolveRunRequest
    ) -> ResolvedRun:
        """Resolve an interrupted attempt against a cancellation preview revision."""
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> ResolvedRun:
            response = ResolutionReceipt.model_validate(value)
            if (
                response.run_id != run_id
                or request.decision != response.decision
                or (request.attempt_id and response.attempt_id != request.attempt_id)
            ):
                raise ValueError("the response identifies a different resolution")
            return ResolvedRun(response, value)

        return await self._request_json(
            "POST",
            RESOLVE_RUN_PATH.format(ns=namespace, run=run_id),
            decode,
            body=request.model_dump(mode="json", exclude_none=True),
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def cancel_run(
        self, namespace: NamespaceName, run_id: RunIdentity, request: CancelRunRequest
    ) -> CancelledRun:
        """Stop scheduling the run and request cancellation of outstanding work.

        Supply the preview revision and an optional reason of 1–2,048
        characters. The reason is recorded. A `cancellation_requested`
        receipt means attempts still hold capacity. Preview again after
        a stale revision or uncertain delivery.
        """
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> CancelledRun:
            response = CancellationReceipt.model_validate(value)
            if response.run_id != run_id:
                raise ValueError("the response identifies a different run")
            return CancelledRun(response, value)

        return await self._request_json(
            "POST",
            CANCEL_RUN_PATH.format(ns=namespace, run=run_id),
            decode,
            body=request.model_dump(mode="json", exclude_none=True),
            response_limit=COMPACT_RESPONSE_BYTES,
        )

    async def get_run_cost(
        self, namespace: NamespaceName, run_id: RunIdentity
    ) -> SavedRunCost:
        """Read cost and token usage recorded so far, including failed attempts.

        Check coverage and unsettled attempts before treating totals as final.
        """
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> SavedRunCost:
            response = RunCostTree.model_validate(value)
            if response.run_id != run_id:
                raise ValueError("the response identifies a different run")
            return SavedRunCost(response, value)

        return await self._request_json(
            "GET",
            RUN_COST_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=COST_BYTES,
        )

    async def attempt_trace(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        attempt_id: AttemptIdentity,
        *,
        view: TraceView = "outline",
        cursor: TraceCursor | None = None,
        limit: int | None = None,
        max_bytes: int | None = None,
    ) -> SavedAttemptTrace:
        """Read one trace view with transcript access, starting with the outline.

        Pass full `run_` and `att_` IDs. Choose a view such as
        `view=TraceViews.TURNS`. For `prompt`, `raw_output` and `turns`,
        continue with `response.next_cursor` as `cursor` for the same attempt
        and view. Only `turns` accepts `limit` (1–50, default 20). The
        `max_bytes` range is 1,024–262,144 (default 65,536).
        """
        try:
            target = TraceArguments(
                namespace=namespace,
                run_id=run_id,
                attempt_id=attempt_id,
                view=view,
                cursor=cursor,
                limit=limit,
                max_bytes=max_bytes,
            )
        except ValidationError as error:
            raise _InvalidTarget(trace_issue(error)) from None

        def decode(value: JsonObject) -> SavedAttemptTrace:
            return SavedAttemptTrace(decode_trace(target, value), value)

        values = (
            ("view", target.view),
            ("cursor", target.cursor),
            ("limit", target.limit),
            ("max_bytes", target.max_bytes),
        )
        return await self._request_json(
            "GET",
            ATTEMPT_TRACE_PATH.format(
                ns=target.namespace, run=target.run_id, attempt=target.attempt_id
            ),
            decode,
            response_limit=PAGE_BYTES,
            query=tuple((name, str(item)) for name, item in values if item is not None),
        )

    async def prune_worktrees(
        self, *, older_than_seconds: int = 0, dry_run: bool = False
    ) -> PrunedWorktrees:
        """Preview or remove private worktrees of finished Personal runs."""
        request = PruneRequest(older_than_seconds=older_than_seconds, dry_run=dry_run)

        def decode(value: JsonObject) -> PrunedWorktrees:
            return PrunedWorktrees(PruneResponse.model_validate(value), value)

        return await self._request_json(
            "POST",
            PRUNE_PATH,
            decode,
            response_limit=1024,
            body=request.model_dump(mode="json"),
        )

    async def list_run_patches(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        *,
        attempt_id: AttemptIdentity | None = None,
        offset: PatchOffset | None = None,
    ) -> SavedRunPatches:
        """List Team Git patch metadata or read one page with transcript access.

        Omit both options for metadata. To read an available patch, pass its
        `attempt_id` and `offset=0`, then follow `response.chunk.next_offset`
        until None. Use `download_run_patch` to verify the complete file.
        """
        try:
            target = PatchArguments(
                namespace=namespace, run_id=run_id, attempt_id=attempt_id, offset=offset
            )
        except ValidationError as error:
            raise _InvalidTarget(patch_issue(error)) from None

        def decode(value: JsonObject) -> SavedRunPatches:
            return SavedRunPatches(decode_patches(target, value), value)

        query = ()
        if target.attempt_id is not None:
            query = (("attempt_id", target.attempt_id), ("offset", str(target.offset)))
        return await self._request_json(
            "GET",
            RUN_PATCHES_PATH.format(ns=target.namespace, run=target.run_id),
            decode,
            response_limit=PATCH_PAGE_BYTES,
            query=query,
        )

    async def download_run_patch(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        *,
        attempt_id: AttemptIdentity,
    ) -> DownloadedRunPatch:
        """Read a Team Git patch into memory and verify its size and SHA-256.

        Requires transcript access. Treat the bytes as untrusted data. This
        operation never writes files or applies changes.
        """
        offset = 0
        summary = None
        data = bytearray()
        while True:
            page = await self.list_run_patches(
                namespace, run_id, attempt_id=attempt_id, offset=offset
            )
            chunk = page.response.chunk
            if chunk is None:
                raise ClientError(Failure.SCHEMA)
            if summary is None:
                summary = page.response.items[0]
            elif summary != page.response.items[0]:
                raise ClientError(Failure.SCHEMA)
            data.extend(chunk.decode())
            if chunk.next_offset is None:
                break
            offset = chunk.next_offset
        if (
            len(data) != summary.size_bytes
            or sha256(data).hexdigest() != summary.sha256
        ):
            raise ClientError(Failure.SCHEMA)
        return DownloadedRunPatch(summary, bytes(data))

    async def get_run_inputs(
        self, namespace: NamespaceName, run_id: RunIdentity
    ) -> SavedRunInputs:
        """Read submitted parameters for any run status with transcript access.

        Above 16 KiB or 32 levels, `response.truncated` is true and
        `response.params` is None.
        """
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> SavedRunInputs:
            response = RunInputs.model_validate(value)
            if response.run_id != run_id:
                raise ValueError("the response identifies a different run")
            return SavedRunInputs(response, value)

        return await self._request_json(
            "GET",
            RUN_INPUTS_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=INPUTS_BYTES,
        )

    async def get_run_review(
        self, namespace: NamespaceName, run_id: RunIdentity
    ) -> ReviewResult:
        """Read timing and currently visible review evidence."""
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> ReviewResult:
            response = RunReview.model_validate(value)
            if (
                response.run_id != run_id
                or run_id not in response.sample
                or not all(
                    entry.run_id == run_id and entry.version_id == response.version_id
                    for entry in response.entries
                )
            ):
                raise ValueError("incorrect run")
            return ReviewResult(response, value)

        return await self._request_json(
            "GET",
            RUN_REVIEW_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=HISTORY_BYTES,
        )

    async def review_run(
        self, namespace: NamespaceName, run_id: RunIdentity, command: ReviewCommand
    ) -> ReviewResult:
        """Submit an explicit operator review action with a stable request key."""
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> ReviewResult:
            response = ReviewReceipt.model_validate(value)
            if (
                response.run_id != run_id
                or response.key != command.key
                or (response.judge_settings is not None)
                != (command.operation.action == "judge_settings")
                or (
                    response.entry.action
                    if response.entry
                    else response.judge.action
                    if response.judge
                    else "judge_settings"
                    if response.judge_settings
                    else "draft"
                )
                != command.operation.action
            ):
                raise ValueError("incorrect receipt")
            return ReviewResult(response, value)

        return await self._request_json(
            "POST",
            RUN_REVIEW_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            body=command.model_dump(
                mode="json",
                exclude_unset=isinstance(command.operation, MatrixRequest)
                and command.operation.mode == "recorded",
            ),
            response_limit=HISTORY_BYTES,
            timeout=self._assessment_timeout
            if self._origin.host == "127.0.0.1"
            and isinstance(command.operation, Assess)
            and command.operation.judge is not False
            else self._timeout,
        )

    async def compare_evals(
        self, namespace: NamespaceName, graph: GraphName, request: EvalCompareRequest
    ) -> ComparedEvals:
        """Compare saved outputs across two versions without starting runs.

        Supply 1–8 distinct run pairs with matching inputs and an expected
        object per pair. Requires transcript access. Check the returned
        counts for regressions and incomplete cases.
        """
        if not all(NAMESPACE.fullmatch(name) for name in (namespace, graph)):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)

        def decode(value: JsonObject) -> ComparedEvals:
            response = EvalReport.model_validate(value)
            if (
                response.graph != graph
                or response.baseline_version_id != request.baseline_version_id
                or response.candidate_version_id != request.candidate_version_id
                or len(response.cases) != len(request.cases)
                or any(
                    row.id != case.id
                    or row.baseline_run_id != case.baseline_run_id
                    or row.candidate_run_id != case.candidate_run_id
                    for row, case in zip(response.cases, request.cases, strict=True)
                )
            ):
                raise ValueError("The response identifies a different comparison.")
            return ComparedEvals(response, value)

        return await self._request_json(
            "POST",
            EVAL_COMPARE_PATH.format(
                ns=quote(namespace, safe=""), graph=quote(graph, safe="")
            ),
            decode,
            body=request.model_dump(mode="json"),
            response_limit=REPORT_BYTES,
        )

    async def get_run_result(
        self, namespace: NamespaceName, run_id: RunIdentity
    ) -> SavedRunResult:
        """Read a successful run's saved output and usage with transcript access.

        This call does not wait. An unfinished, failed or cancelled run raises
        `ApiError` with status 409. Inspect run events for the current state.
        """
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> SavedRunResult:
            response = RunResult.model_validate(value)
            if response.run_id != run_id:
                raise ValueError("the response identifies a different run")
            return SavedRunResult(response, value)

        return await self._request_json(
            "GET",
            RUN_RESULT_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=RESULT_BYTES,
        )

    async def list_run_actions(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        *,
        limit: str | None = None,
        cursor: EventCursor | None = None,
        lookup: str | None = None,
    ) -> ListedActions:
        """Read recorded draft change request status for a run.

        Pass `limit` as a decimal string from 1 to 100 (default 100) and
        `response.next_cursor` as `cursor` to continue.
        """
        validate_target(namespace, "run_id", run_id)
        values = (("limit", limit), ("cursor", cursor), ("lookup", lookup))

        def decode(value: JsonObject) -> ListedActions:
            response = ExternalActionPage.model_validate(value)
            if response.run_id != run_id:
                raise ValueError("the response identifies a different run")
            query = ActionsQuery(
                limit=DEFAULT_LIMIT if limit is None else int(limit), cursor=cursor
            )
            count = len(response.items)
            if lookup is not None and any(
                isinstance(item, ExternalActionItem) or item.intent_digest != lookup
                for item in response.items
            ):
                raise ValueError("invalid receipt lookup")
            if count > query.limit or (
                response.next_cursor is not None
                and (count != query.limit or response.next_cursor == query.cursor)
            ):
                raise ValueError("invalid action page continuation")
            return ListedActions(response, value)

        return await self._request_json(
            "GET",
            RUN_ACTIONS_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=PAGE_BYTES,
            query=tuple((name, value) for name, value in values if value is not None),
        )

    async def list_run_artifacts(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        *,
        limit: str | None = None,
        cursor: ArtifactCursor | None = None,
    ) -> ListedArtifacts:
        """List published artifact metadata by ascending artifact ID.

        Pass `limit` as a decimal string from 1 to 100 (default 100) and
        `response.next_cursor` as `cursor` to continue. Use `get_artifact`
        to inspect a preview.
        """
        validate_target(namespace, "run_id", run_id)
        values = (("limit", limit), ("cursor", cursor))

        def decode(value: JsonObject) -> ListedArtifacts:
            response = ArtifactPage.model_validate(value)
            if any(item.run_id != run_id for item in response.items):
                raise ValueError("the response identifies a different run")
            return ListedArtifacts(response, value)

        return await self._request_json(
            "GET",
            RUN_ARTIFACTS_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=ARTIFACT_PAGE_BYTES,
            query=tuple((name, value) for name, value in values if value is not None),
        )

    async def get_artifact(
        self, namespace: NamespaceName, artifact_id: str
    ) -> SavedArtifactDetail:
        """Read published artifact metadata by ID and any available preview.

        A preview requires transcript access and retained content within
        16 KiB and 32 levels.
        """
        validate_target(namespace, "artifact_id", artifact_id)

        def decode(value: JsonObject) -> SavedArtifactDetail:
            response = ArtifactDetail.model_validate(value)
            if response.id != artifact_id:
                raise ValueError("the response identifies a different artifact")
            return SavedArtifactDetail(response, value)

        return await self._request_json(
            "GET",
            ARTIFACT_DETAIL_PATH.format(
                ns=quote(namespace, safe=""), art=quote(artifact_id, safe="")
            ),
            decode,
            response_limit=ARTIFACT_DETAIL_BYTES,
        )

    async def get_artifact_lineage(
        self,
        namespace: NamespaceName,
        artifact_id: str,
        *,
        direction: LineageDirection,
        limit: str | None = None,
        cursor: ArtifactCursor | None = None,
    ) -> ListedArtifactLineage:
        """Read published inputs upstream or consumers downstream of an artifact.

        Choose `LineageDirections.UPSTREAM` or `LineageDirections.DOWNSTREAM`.
        Pass `limit` as a decimal string from 1 to 100 (default 100). Continue
        with `response.next_cursor` as `cursor` for the same direction.
        """
        validate_target(namespace, "artifact_id", artifact_id)
        values = (("direction", direction), ("limit", limit), ("cursor", cursor))

        def decode(value: JsonObject) -> ListedArtifactLineage:
            response = LineagePage.model_validate(value)
            if response.artifact_id != artifact_id or response.direction != direction:
                raise ValueError("the response does not match the lineage request")
            return ListedArtifactLineage(response, value)

        return await self._request_json(
            "GET",
            ARTIFACT_LINEAGE_PATH.format(
                ns=quote(namespace, safe=""), art=quote(artifact_id, safe="")
            ),
            decode,
            response_limit=ARTIFACT_PAGE_BYTES,
            query=tuple((name, value) for name, value in values if value is not None),
        )

    async def get_current_session(
        self, *, cursor: EventCursor | None = None
    ) -> CurrentSession:
        """Read the user identity and up to 100 readable namespaces.

        Pass `response.next_cursor` as `cursor` with the same credential to
        continue. Each namespace indicates transcript access.
        """

        def decode(value: JsonObject) -> CurrentSession:
            page = CurrentSessionPage.model_validate(value)
            if len({item.name for item in page.items}) != len(page.items) or (
                page.next_cursor is not None
                and (page.next_cursor == cursor or len(page.items) != DEFAULT_LIMIT)
            ):
                raise ValueError("invalid current session page")
            return CurrentSession(page, value)

        return await self._request_json(
            "GET",
            "/api/v1/auth/current-session",
            decode,
            response_limit=PAGE_BYTES,
            query=() if cursor is None else (("cursor", cursor),),
        )

    async def list_run_events(
        self,
        namespace: NamespaceName,
        run_id: RunIdentity,
        *,
        limit: str | None = None,
        cursor: EventCursor | None = None,
        follow: Literal[False] = False,
    ) -> ListedRunEvents:
        """Read run events newest first, including public node and attempt IDs.

        Pass `limit` as a decimal string from 1 to 100 (default 100) and
        `response.next_cursor` as `cursor` for older events. Leave `follow`
        false. The API rejects streaming requests with HTTP 422.
        """
        validate_target(namespace, "run_id", run_id)

        def decode(value: JsonObject) -> ListedRunEvents:
            page = RunEventPage.model_validate(value)
            if any(event.run_id != run_id for event in page.items):
                raise ValueError("the response identifies a different run")
            return ListedRunEvents(page, value)

        values = (
            ("limit", limit),
            ("cursor", cursor),
            ("follow", "true" if follow else None),
        )
        return await self._request_json(
            "GET",
            RUN_EVENTS_PATH.format(
                ns=quote(namespace, safe=""), run=quote(run_id, safe="")
            ),
            decode,
            response_limit=PAGE_BYTES,
            query=tuple((name, value) for name, value in values if value is not None),
        )

    async def claim_worker(
        self, worker_id: WorkerName, request: WorkerClaimRequest
    ) -> WorkerClaimResponse:
        """Claim at most one attempt for a registered worker.

        Use the registered runtime, incarnation and execution domain with
        `request.max=1`. A response with `claim=None` grants no work.
        """
        if re.fullmatch(r"[!-~]{1,255}", worker_id) is None:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        segment = quote(worker_id, safe="").replace(".", "%2E")
        result = await self._request_json(
            "POST",
            f"/api/v1/workers/{segment}/claims",
            decoded_claim,
            response_limit=MAX_CLAIM_BYTES,
            claim=(worker_id, request),
            body=parse_json_object(request.model_dump(mode="json")),
        )

        if self._embedded is not None:
            self._embedded.record(result.claim)
        return result

    async def grant_history(
        self, attempt_id: str, query: WorkerHistoryQuery
    ) -> GrantHistoryPage:
        """Read a page of grant history for a worker's attempt.

        Supply the lease, dispatcher, snapshot and verified prefix position
        in `query`. Use the worker's attempt ID from the claim.
        """
        if re.fullmatch(r"[!-~]{1,256}", attempt_id) is None:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        return await self._request_json(
            "GET",
            GRANT_HISTORY_PATH.format(
                att=quote(attempt_id, safe="").replace(".", "%2E")
            ),
            GrantHistoryPage.model_validate,
            response_limit=MAX_ENVELOPE_BYTES,
            query=tuple(
                (name, str(value))
                for name, value in query.model_dump(exclude_none=True).items()
            ),
            history=True,
        )

    async def report_usage(
        self, attempt_id: str, report: UsageReport
    ) -> AcceptedUsageReport:
        """Record usage for the attempt's lease and return accepted rows and costs.

        Include coverage and up to 64 rows, one per model, in `report`.
        """
        body = parse_json_object(
            report.model_dump(mode="json"),
            max_depth=DEFAULT_MAX_DEPTH + 3,
            max_bytes=USAGE_JSON_BYTES,
        )
        return await self._request_json(
            "POST",
            USAGE_PATH.format(att=quote(attempt_id, safe="")),
            accepted_usage_report,
            response_limit=USAGE_JSON_BYTES,
            body=body,
        )

    async def heartbeat_attempt(
        self, attempt_id: str, heartbeat: WorkerHeartbeat
    ) -> HeartbeatResponse:
        """Report attempt liveness for the current lease epoch and dispatcher.

        Check the returned lease expiry, desired state and permitted actions
        before continuing work.
        """
        if re.fullmatch(r"[!-~]{1,256}", attempt_id) is None:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        return await self._request_json(
            "POST",
            HEARTBEAT_PATH.format(att=quote(attempt_id, safe="").replace(".", "%2E")),
            heartbeat_response,
            response_limit=HEARTBEAT_JSON_BYTES,
            body=parse_json_object(
                heartbeat.model_dump(mode="json"), max_bytes=HEARTBEAT_JSON_BYTES
            ),
        )

    async def admin_members(self, command: AdminMembersCommand) -> AdminResult:
        """List, set or remove namespace memberships.

        For `set`, supply the owner ID and all six permission flags. This
        replaces the member's permissions. Removal takes only the namespace
        and owner ID.
        """
        if not NAMESPACE.fullmatch(command.namespace):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        permissions = {
            "viewer": command.viewer,
            "operator": command.operator,
            "editor": command.editor,
            "admin": command.admin,
            "transcripts": command.transcripts,
            "approve": command.approve,
        }
        flags_supplied = any(flag is not None for flag in permissions.values())
        if command.action == "list":
            if command.owner_id is not None or flags_supplied:
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            return await self._request_json(
                "GET",
                ADMIN_MEMBERSHIPS_PATH.format(ns=command.namespace),
                lambda value: AdminResult(
                    MemberList.model_validate(value).model_dump(mode="json")
                ),
                response_limit=ADMIN_RESPONSE_BYTES,
            )
        if command.owner_id is None or not ULID_KEY.fullmatch(command.owner_id):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        path = ADMIN_MEMBERSHIP_PATH.format(
            ns=command.namespace, owner_id=command.owner_id
        )
        if command.action == "remove":
            if flags_supplied:
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            removed = MembershipRemoved(
                namespace=command.namespace, owner_id=command.owner_id, removed=True
            )
            return await self._request_json(
                "DELETE",
                path,
                lambda _value: AdminResult(removed.model_dump(mode="json")),
                response_limit=COMPACT_RESPONSE_BYTES,
                success=NO_CONTENT,
            )
        if any(flag is None for flag in permissions.values()):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        flags = MembershipFlags.model_validate(permissions)
        return await self._request_json(
            "PUT",
            path,
            lambda value: AdminResult(
                MemberRecord.model_validate(value).model_dump(mode="json")
            ),
            response_limit=ADMIN_RESPONSE_BYTES,
            body=flags.model_dump(mode="json"),
        )

    async def admin_account(self, command: AdminAccountCommand) -> AdminResult:
        """Read or change the graph service account for a namespace.

        Supply `enabled` only for `set` to enable or disable the account.
        """
        if not NAMESPACE.fullmatch(command.namespace) or not NAMESPACE.fullmatch(
            command.graph
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        path = ADMIN_GRAPH_ACCOUNT_PATH.format(
            ns=command.namespace, graph=command.graph
        )
        if command.action == "show":
            if command.enabled is not None:
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            return await self._request_json(
                "GET",
                path,
                lambda value: AdminResult(
                    GraphAccountState.model_validate(value).model_dump(mode="json")
                ),
                response_limit=COMPACT_RESPONSE_BYTES,
            )
        if command.enabled is None:
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        body = GraphAccountUpdate(enabled=command.enabled)
        return await self._request_json(
            "PUT",
            path,
            lambda value: AdminResult(
                GraphAccountState.model_validate(value).model_dump(mode="json")
            ),
            response_limit=COMPACT_RESPONSE_BYTES,
            body=body.model_dump(mode="json"),
        )

    async def admin_identities(self, command: AdminIdentitiesCommand) -> AdminResult:
        """Create a team identity or change its enabled state.

        Create by issuer and subject, enabled by default. For `set`, provide
        the owner ID and desired enabled state.
        """
        if command.action == "create":
            if (
                command.owner_id is not None
                or command.issuer is None
                or command.subject is None
            ):
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            body = IdentityCreate(
                issuer=command.issuer,
                subject=command.subject,
                enabled=True if command.enabled is None else command.enabled,
            )
            return await self._request_json(
                "POST",
                ADMIN_IDENTITIES_PATH,
                lambda value: AdminResult(
                    IdentityRecord.model_validate(value).model_dump(mode="json")
                ),
                response_limit=COMPACT_RESPONSE_BYTES,
                body=body.model_dump(mode="json"),
                success=CREATED,
            )
        if (
            command.owner_id is None
            or not ULID_KEY.fullmatch(command.owner_id)
            or command.issuer is not None
            or command.subject is not None
            or command.enabled is None
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        update_body = IdentityUpdate(enabled=command.enabled)
        return await self._request_json(
            "PATCH",
            ADMIN_IDENTITY_PATH.format(owner_id=command.owner_id),
            lambda value: AdminResult(
                IdentityRecord.model_validate(value).model_dump(mode="json")
            ),
            response_limit=COMPACT_RESPONSE_BYTES,
            body=update_body.model_dump(mode="json"),
        )

    async def admin_tokens(self, command: AdminTokensCommand) -> AdminResult:
        """Revoke a team credential by token ID and return confirmation.

        Use the token ID in `command`, keeping the bearer value private.
        """
        if not ULID_KEY.fullmatch(command.token_id):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        revoked = TokenRevoked(revoked=True)
        return await self._request_json(
            "DELETE",
            ADMIN_CREDENTIAL_PATH.format(token_id=command.token_id),
            lambda _value: AdminResult(revoked.model_dump(mode="json")),
            response_limit=COMPACT_RESPONSE_BYTES,
            success=NO_CONTENT,
        )

    def _require_available(self) -> None:
        if self._closing is not None:
            raise RuntimeError("The API client is closed.")
        if self._private and (
            self._active
            or self._upload is not None
            and self._upload.closing is not None
        ):
            refused = ClientError(Failure.POOL, Outcome.NOT_SENT)
            self._report("client_error", refused.correlation, refused.code)
            raise refused

    async def _request_json(
        self,
        method: str,
        path: str,
        decode: Callable[[JsonObject], T],
        *,
        response_limit: int,
        body: JsonObject | RequestUploadBody | None = None,
        success: frozenset[int] = OK,
        headers: tuple[tuple[str, str], ...] = (),
        query: tuple[tuple[str, str], ...] = (),
        history: bool = False,
        claim: tuple[str, WorkerClaimRequest | RequestUploadRequest] | None = None,
        deadline: float | None = None,
        timeout: float | None = None,
    ) -> T:
        self._require_available()
        if (
            not path.startswith("/")
            or path.startswith("//")
            or any(char in path for char in "\\?#")
        ):
            raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
        exchange = Exchange(tls=self._origin.scheme == "https")
        loop = asyncio.get_running_loop()
        limit = loop.time() + (self._timeout if timeout is None else timeout)
        deadline = limit if deadline is None else min(limit, deadline)
        embedded = self._embedded
        call = None
        if embedded is not None:
            call = embedded.prepare(claim, deadline)
            if call is None:
                refused = exchange.failure(Failure.DESTINATION_POLICY)
                self._report("client_error", refused.correlation, refused.code)
                raise refused
            if isinstance(body, RequestUploadBody):
                body.bind(call.payload_allowed)
        task = asyncio.create_task(
            self._exchange(
                method,
                path,
                decode,
                response_limit,
                (body, headers, query),
                success,
                exchange,
                history,
            )
        )
        self._active[task] = exchange.scope
        if embedded is not None and call is not None:
            embedded.start(call, task)
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    try:
                        await asyncio.shield(task)
                    except (ApiError, ClientError):
                        if loop.time() < deadline:
                            raise
                    if loop.time() >= deadline:
                        raise exchange.failure(Failure.DEADLINE) from None
                    result = task.result()
                    if not exchange.source_released:
                        raise exchange.failure(Failure.STREAM)
            except TimeoutError:
                await self._cancel_exchange(exchange, task)
                if embedded is not None:
                    await checkpoint_if_cancelled()
                raise exchange.failure(Failure.DEADLINE) from None
        except asyncio.CancelledError:
            try:
                await self._cancel_exchange(exchange, task)
            finally:
                self._report("cancelled", Correlation(exchange.request_id))
            raise
        except ClientError as error:
            self._report("client_error", error.correlation, error.code)
            raise
        except ApiError as error:
            code = error.code if error.code in API_STATUSES else "additive"
            self._report("api_error", error.correlation, code, error.status)
            raise
        else:
            self._report("ok", Correlation(exchange.request_id), status=exchange.status)
            return result
        finally:
            if embedded is not None:
                embedded.finish()
            del self._active[task]

    async def _cancel_exchange(
        self, exchange: Exchange, task: asyncio.Task[object]
    ) -> None:
        exchange.scope.cancel()
        with CancelScope(shield=True) if self._embedded is not None else nullcontext():
            await settle(asyncio.gather(task, return_exceptions=True))

    async def _exchange(
        self,
        method: str,
        path: str,
        decode: Callable[[JsonObject], T],
        response_limit: int,
        payload: tuple[
            JsonObject | RequestUploadBody | None,
            tuple[tuple[str, str], ...],
            tuple[tuple[str, str], ...],
        ],
        success: frozenset[int],
        exchange: Exchange,
        history: bool,
    ) -> T:
        body, headers, query = payload
        try:
            request = httpx.Request(
                method,
                self._origin.copy_with(path=path),
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    **dict(headers),
                },
                json=None if isinstance(body, RequestUploadBody) else body,
                content=body if isinstance(body, RequestUploadBody) else None,
                params=query,
                extensions={"trace": exchange.observe},
            )
            with exchange.scope, exchange.handoff:
                async with self._history_admission.enter(
                    exchange.scope, history=history
                ):
                    status, content = await self._receive(
                        request, response_limit, success, exchange
                    )
                    return self._decode_response(
                        content, status, decode, response_limit, success, exchange
                    )
            raise asyncio.CancelledError
        finally:
            if isinstance(body, RequestUploadBody):
                body.unbind()
                if body.owner is not None:
                    with CancelScope(shield=True):
                        exchange.source_released = await settle(body.owner.close())

    async def _receive(
        self,
        request: httpx.Request,
        response_limit: int,
        success: frozenset[int],
        exchange: Exchange,
    ) -> tuple[int, bytes]:
        try:
            if isinstance(self._transport, InProcessTransport):
                response = await self._transport.receive(
                    request, response_limit, exchange.mark_sending
                )
            else:
                response = await self._transport.handle_async_request(request)
            try:
                exchange.status = response.status_code
                ids = response.headers.get_list("X-Request-ID")
                exchange.request_id = self._safe_id(ids[0]) if len(ids) == 1 else None
                content = await read_body(response, response_limit, success, exchange)
                return response.status_code, content
            finally:
                with CancelScope(shield=True):
                    await response.aclose()
        except AsgiResponseLimit:
            raise exchange.failure(Failure.RESPONSE_LIMIT) from None
        except (AsgiResponseIncomplete, RequestUploadStreamIncomplete):
            raise exchange.failure(Failure.STREAM) from None
        except (
            httpcore.ConnectError,
            httpx.ConnectError,
            ssl.SSLCertVerificationError,
        ) as error:
            if _certificate_failure(error):
                failure = exchange.failure(Failure.TLS)
                raise CertificateVerificationError(
                    failure.outcome, failure.correlation
                ) from None
            reason = Failure.TLS if exchange.tls_failed else Failure.CONNECTION
            raise exchange.failure(reason) from None
        except httpcore.PoolTimeout:
            raise exchange.failure(Failure.POOL) from None
        except (httpcore.NetworkError, httpcore.ProtocolError):
            raise exchange.failure(Failure.STREAM) from None

    def _decode_response(
        self,
        content: bytes,
        status: int,
        decode: Callable[[JsonObject], T],
        response_limit: int,
        success: frozenset[int],
        exchange: Exchange,
    ) -> T:
        if status == 204 and status in success:
            if content:
                raise exchange.failure(Failure.STATUS_ENVELOPE)
            try:
                return decode({})
            except (ValueError, KeyError, TypeError):
                raise exchange.failure(Failure.SCHEMA) from None
        lossless = status in success and decode is decoded_claim
        try:
            raw: object = (
                ObjectReader(content.decode("utf-8"), allow_whitespace=True).object()
                if lossless
                else json.loads(
                    content.decode("utf-8"),
                    object_pairs_hook=unique_object,
                    parse_constant=reject_constant,
                )
            )
        except (ValueError, RecursionError):
            reason = Failure.JSON if status in success else Failure.STATUS_ENVELOPE
            raise exchange.failure(reason) from None
        try:
            value = (
                cast(JsonObject, raw)
                if lossless
                else parse_json_object(
                    raw, max_depth=JSON_DEPTH, max_bytes=response_limit
                )
            )
        except JsonShapeError:
            reason = Failure.SCHEMA if status in success else Failure.STATUS_ENVELOPE
            raise exchange.failure(reason) from None
        if status >= 400:
            raise self._api_error(value, content, status, exchange)
        try:
            decoded = decode(value)
            if isinstance(decoded, TriggeredRun):
                if status == 200 and isinstance(decoded.response, AcceptedRun):
                    return replace(decoded, replayed=True)
                if status == 201 and isinstance(decoded.response, SkippedRun):
                    raise ValueError("A created run cannot be an overlap skip.")
            return decoded
        except (ValueError, KeyError, TypeError):
            raise exchange.failure(Failure.SCHEMA) from None

    def _api_error(
        self, value: JsonObject, content: bytes, status: int, exchange: Exchange
    ) -> ApiError:
        try:
            error = ApiErrorFields.model_validate(value.get("error"))
            failure_reason = None
            if (
                error.code == ApiErrorCode.CONFLICT
                and "failure_reason" in error.details
            ):
                reason = FAILURE_REASON.validate_python(error.details["failure_reason"])
                if error.details.get("reason") in ("run_failed", "run_cancelled"):
                    failure_reason = reason
            expected_status = API_STATUSES.get(error.code)
            if expected_status is not None:
                if expected_status != status:
                    raise exchange.failure(Failure.STATUS_ENVELOPE)
                require_api_error_fields(
                    ApiErrorCode(error.code), error.message, error.retryable
                )
        except (ValidationError, PydanticCustomError):
            raise exchange.failure(Failure.STATUS_ENVELOPE) from None
        original = self._safe_id(error.request_id)
        correlation = Correlation(
            exchange.request_id,
            original
            if exchange.request_id is not None and original != exchange.request_id
            else None,
        )
        return ApiError(
            status,
            error.code,
            value,
            content,
            correlation,
            failure_reason=failure_reason,
        )

    def _safe_id(self, value: str) -> str | None:
        if REQUEST_ID.fullmatch(value) and self._token not in value:
            return value
        return None

    def _report(
        self,
        outcome: str,
        correlation: Correlation,
        code: str | None = None,
        status: int | None = None,
    ) -> None:
        if self._logger is None:
            return
        context: dict[str, str] = {}
        fields: dict[str, object] = {"outcome": outcome}
        if correlation.request_id is not None:
            context["request_id"] = correlation.request_id
        if correlation.replayed_request_id is not None:
            context["replayed_request_id"] = correlation.replayed_request_id
        if code is not None:
            fields["code"] = code
        if status is not None:
            fields["status"] = status
        level = Level.WARNING if outcome == "client_error" else Level.DEBUG
        Context().run(self._logger.bind(**context).emit_at, level, COMPLETED, **fields)


async def read_body(
    response: httpx.Response, limit: int, success: frozenset[int], exchange: Exchange
) -> bytes:
    status = response.status_code
    if status not in success and not 400 <= status < 600:
        raise exchange.failure(Failure.STATUS_ENVELOPE)
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise exchange.failure(Failure.STATUS_ENVELOPE)
    content = bytearray()
    async for chunk in response.aiter_raw():
        if len(chunk) > limit - len(content):
            raise exchange.failure(Failure.RESPONSE_LIMIT)
        content.extend(chunk)
    return bytes(content)
