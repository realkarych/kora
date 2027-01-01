import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import and_, case, false, func, literal_column, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_sources import ClaimSourceReadLimits, read_claim_source_admission
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    DatabaseWriterFailure,
    DatabaseWriterRejected,
)
from kora.db.deadline_discovery_v1 import LEASE_ROWS
from kora.db.graph_value_json import GraphValueRejected
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.identifiers import (
    IDENTIFIER_LENGTH,
    Clock,
    IdentifierGenerator,
    is_identifier,
)
from kora.db.tables import (
    FINISHED_NODE_STATUSES,
    approval_request,
    attempt,
    event,
    node_instance,
    run,
    wait,
)
from kora.db.types import PATH_LENGTH, normalise_timestamp
from kora.engine.bound_approval import BoundApprovalError, expire_repair_review
from kora.engine.cancellation import CancellationOutcome, read_pending_state
from kora.engine.claim_context import ClaimRun, claim_record
from kora.engine.completion_models import REPORT_OUTCOMES
from kora.engine.dependency_settlement import reconcile_mapped_routes
from kora.engine.expiry import observe_attempt_expiry, record_run_expiry
from kora.engine.expiry_context import ExpiryContext, ExpiryFailed, ExpiryState
from kora.engine.expiry_reads import read_expiry_run_source
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import (
    GraphVersionIdentityLimits,
    GraphVersionPin,
    graph_version_read_hash_bytes,
    read_graph_version_identity,
)
from kora.engine.inbox import StaleReview, resolve_review
from kora.engine.lease_recovery import close_undispatched_attempt, recover_expired_lease
from kora.engine.locks import Scope, ScopeDeadlineExpired, ScopeKind, TransitionLocks
from kora.engine.pending_promotion import (
    StagingProfile,
    recorded_inventory,
    staging_node_limit,
)
from kora.engine.repair_dispatch import advance_publication
from kora.engine.run_promotion_read import PromotionReadLimits
from kora.engine.run_settlement import QueuedTeamAttempt, RunSettlementState, settle_run
from kora.engine.team_execution import TeamExecution
from kora.engine.wait_events import activate_wait_event, due_wait_event
from kora.ir.agent_workspace import PersonalHarness, RepositoryGrant
from kora.ir.checked_review import KINDS
from kora.ir.document import GraphDocument
from kora.ir.personal_dag import MAX_ATTEMPTS, RETRYABLE
from kora.protocols.policy import is_node_path
from kora.protocols.publisher import PublisherRefused

STAGING_PAIR_BYTES = 16 * 1024**2
STAGING_IDENTITY = GraphVersionIdentityLimits(
    STAGING_PAIR_BYTES, graph_version_read_hash_bytes(STAGING_PAIR_BYTES)
)


async def _compatible_graph(
    connection: AsyncConnection,
    scope: GraphResourceScope,
    profile: StagingProfile,
    *,
    recorded_routes: bool = False,
) -> tuple[GraphVersionPin, GraphDocument] | None:
    try:
        version = await acquire_graph_version(
            connection,
            scope.namespace_id,
            scope.graph_id,
            scope.version_id,
            max_encoded_bytes=STAGING_IDENTITY.max_encoded_bytes,
        )
        if version is None:
            return None
        pin = GraphVersionPin(
            scope.graph_id,
            scope.version_id,
            version.digests[1].decode(version.encoding),
        )
        checked = read_graph_version_identity(version, pin, limits=STAGING_IDENTITY)
        document = GraphDocument.model_validate(checked.values.ir)
    except (GraphValueRejected, UnicodeDecodeError, ValidationError):
        return None
    if not profile.compatible(document) and not (
        recorded_routes and profile.compatible(document, recorded_routes=True)
    ):
        return None
    return pin, document


async def admit_staging_inventory(
    connection: AsyncConnection,
    run_id: str,
    *,
    personal_codex: bool = False,
    checked_reviews: bool = False,
    team_agent: bool = False,
    local_team: bool = False,
    harness: str | None = None,
    runtime_name: str | None = None,
    personal_harnesses: frozenset[PersonalHarness] = frozenset(),
    repository_grants: tuple[RepositoryGrant, ...] = (),
    expected_nodes: dict[str, str] | None = None,
) -> bool:
    profile = StagingProfile(
        personal_codex=personal_codex,
        checked_reviews=checked_reviews,
        team_agent=team_agent,
        local_team=local_team,
        harness=harness,
        runtime_name=runtime_name,
        personal_harnesses=personal_harnesses,
        repository_grants=repository_grants,
    )
    if not await _admitted_nodes(connection, run_id, profile, expected_nodes):
        return False
    if not profile.configured:
        return True
    fields = (run.c.namespace_id, run.c.graph_id, run.c.graph_version_id)
    parent = (
        await connection.execute(
            select(*fields).where(
                run.c.id == run_id,
                *(
                    func.octet_length(field) <= 2 * IDENTIFIER_LENGTH
                    for field in fields
                ),
            )
        )
    ).one_or_none()
    if parent is None or not all(
        type(value) is str and is_identifier(value) for value in parent
    ):
        return False
    scope = GraphResourceScope(
        parent.namespace_id, parent.graph_id, parent.graph_version_id
    )
    return await _compatible_graph(connection, scope, profile) is not None


async def _admitted_nodes(
    connection: AsyncConnection,
    run_id: str,
    profile: StagingProfile,
    expected_nodes: dict[str, str] | None = None,
) -> bool:
    personal_codex = profile.personal_codex or profile.local_team
    checked_reviews = profile.checked_reviews
    node = node_instance.c
    limit = staging_node_limit(
        personal_codex=personal_codex, checked_reviews=checked_reviews
    )
    if not limit:
        return False
    staged_node = and_(
        or_(
            and_(node.top_level.is_(True), node.subgraph_attempt == 1),
            and_(
                node.subgraph_attempt.between(1, MAX_ATTEMPTS),
                or_(node.top_level.is_(False), node.kind == "subgraph"),
            )
            if personal_codex
            else false(),
        ),
        or_(
            node.kind.in_(
                ("agent", "command")
                if profile.personal_codex
                else ("agent", "command", "human_input")
            ),
            and_(
                node.kind.in_(
                    ("branch", "subgraph") if personal_codex else ("branch",)
                ),
                node.current_attempt_id.is_(None),
                node.attempt_count == 0,
            ),
        ),
        func.octet_length(node.id) <= 4 * IDENTIFIER_LENGTH,
        func.octet_length(node.node_path) <= 4 * PATH_LENGTH,
    )
    nodes = select(
        node.id, staged_node.label("staged"), (node.kind == "branch").label("branch")
    ).where(node.run_id == run_id)
    inventory = nodes.limit(limit + 1).cte()
    ids = select(inventory.c.id)
    attempts = select(1).where(attempt.c.node_instance_id.in_(ids))
    permitted = ~attempts.limit(1).offset(1).exists()
    waits = (
        select(
            case(
                (func.octet_length(wait.c.id) <= 4 * IDENTIFIER_LENGTH, wait.c.id)
            ).label("id"),
            (wait.c.kind == "admission").label("admitted"),
            wait.c.node_instance_id,
        )
        .where(wait.c.node_instance_id.in_(ids), wait.c.status == "open")
        .limit(limit + 1 if personal_codex else 2)
        .cte()
    )
    open_waits = select(1).select_from(waits)
    permitted_waits = ~open_waits.offset(1).exists()
    if personal_codex:
        current = (
            select(attempt.c.id)
            .join(node_instance, attempt.c.node_instance_id == node.id)
            .where(
                node.id.in_(ids),
                node.kind.in_(("agent", "command")),
                node.attempt_count.between(1, MAX_ATTEMPTS),
                node.current_attempt_id == attempt.c.id,
                attempt.c.number == node.attempt_count,
            )
        )
        earlier = (
            select(attempt.c.id)
            .join(node_instance, attempt.c.node_instance_id == node.id)
            .where(
                node.id.in_(ids),
                attempt.c.number.between(1, node.attempt_count - 1),
                attempt.c.status == "failed",
                or_(
                    attempt.c.error_class.in_(RETRYABLE),
                    and_(
                        attempt.c.error_class == "infrastructure",
                        select(event.c.id)
                        .where(
                            event.c.run_id == run_id,
                            event.c.attempt_id == attempt.c.id,
                            event.c.kind == "run.retry_authorized",
                            event.c.at == attempt.c.finished_at,
                        )
                        .exists()
                        if profile.personal_codex
                        else false(),
                    ),
                ),
                attempt.c.recovery_required.is_(False),
                attempt.c.execution_state == "stopped",
                attempt.c.current_dispatcher_open.is_(False),
                attempt.c.lease_owner.is_(None),
            )
        )
        permitted = and_(
            ~attempts.offset(limit * MAX_ATTEMPTS).exists(),
            select(func.count())
            .select_from(attempt)
            .where(attempt.c.node_instance_id.in_(ids))
            .scalar_subquery()
            == select(func.sum(node.attempt_count))
            .where(node.id.in_(ids))
            .scalar_subquery(),
            ~select(1)
            .where(
                attempt.c.node_instance_id.in_(ids),
                attempt.c.id.not_in(current),
                attempt.c.id.not_in(earlier),
            )
            .exists(),
            ~select(1)
            .where(
                node.id.in_(ids),
                or_(
                    ~node.attempt_count.between(0, MAX_ATTEMPTS),
                    and_(node.attempt_count == 0, node.current_attempt_id.is_not(None)),
                    and_(
                        node.attempt_count > 0,
                        or_(
                            node.current_attempt_id.is_(None),
                            node.current_attempt_id.not_in(current),
                        ),
                    ),
                ),
            )
            .exists(),
        )
        waiting = select(node.id).where(
            node.id.in_(ids),
            node.kind.in_(("agent", "command")),
            node.status == "waiting",
            node.current_attempt_id.is_(None),
            node.attempt_count == 0,
        )
        permitted_waits = and_(
            ~open_waits.offset(limit).exists(),
            ~open_waits.where(waits.c.node_instance_id.not_in(waiting)).exists(),
            ~open_waits.group_by(waits.c.node_instance_id)
            .having(func.count() > 1)
            .exists(),
        )
    approvals = select(1).where(approval_request.c.wait_id == waits.c.id).exists()
    unsupported_wait = select(1).where(
        or_(waits.c.id.is_(None), waits.c.admitted.is_not(True), approvals)
    )
    parent = run.c
    admitted = select(1).where(
        parent.id == run_id,
        parent.target_key.is_(None),
        parent.target_held_since.is_(None),
        ids.exists(),
        ~ids.offset(limit).exists(),
        ~ids.where(inventory.c.branch.is_(False)).offset(limit - 1).exists()
        if not personal_codex
        else ids.where(inventory.c.branch.is_(False)).exists(),
        ~ids.where(inventory.c.branch.is_(True)).offset(1).exists()
        if not personal_codex
        else ~ids.offset(limit).exists(),
        ~ids.where(inventory.c.staged.is_not(True)).exists(),
        permitted,
        permitted_waits,
        ~unsupported_wait.exists(),
    )
    if not checked_reviews:
        return await connection.scalar(admitted) is not None
    rows = await connection.execute(
        select(node.node_path, node.kind)
        .where(node.run_id == run_id, admitted.exists())
        .limit(limit + 1)
    )
    actual = {path: kind for path, kind in rows}
    if expected_nodes is not None and actual != expected_nodes:
        return False
    return recorded_inventory(actual)


async def retire_scheduling_mark(context: ExpiryContext) -> None:
    nodes = select(node_instance.c.id).where(node_instance.c.run_id == context.run_id)
    unfinished = nodes.where(node_instance.c.status.not_in(FINISHED_NODE_STATUSES))
    pending = select(1).where(
        attempt.c.node_instance_id.in_(nodes),
        or_(
            attempt.c.status.not_in(REPORT_OUTCOMES),
            attempt.c.execution_state.not_in(("stopped", "not_started")),
            attempt.c.recovery_required,
        ),
    )
    waiting = select(1).where(
        wait.c.node_instance_id.in_(nodes), wait.c.status == "open"
    )
    await context.connection.execute(
        update(run)
        .where(
            run.c.id == context.run_id,
            run.c.needs_scheduling,
            run.c.target_held_since.is_(None),
            ~unfinished.exists(),
            ~pending.exists(),
            ~waiting.exists(),
        )
        .values(needs_scheduling=False)
    )


@dataclass(frozen=True, slots=True)
class StagingMaintenance:
    database: Database
    limits: PromotionReadLimits
    attempt_bytes: int
    clock: Clock
    identifiers: IdentifierGenerator
    runtime: str
    personal_codex: bool = False
    team: TeamExecution | None = None
    sources: ClaimSourceReadLimits | None = None
    checked_reviews: bool = False
    team_agent: bool = False
    harness: str | None = None
    runtime_name: str | None = None
    repository_grants: tuple[RepositoryGrant, ...] = ()
    personal_harnesses: frozenset[PersonalHarness] = frozenset()

    def _profile(self) -> StagingProfile:
        team = self.team
        return StagingProfile(
            personal_codex=self.personal_codex,
            checked_reviews=self.checked_reviews
            or (team is not None and team.checked_reviews),
            team_agent=self.team_agent or team is not None,
            local_team=team is not None and team.local_team,
            harness=team.harness
            if team is not None and self.harness is None
            else self.harness,
            runtime_name=team.runtime
            if team is not None and self.runtime_name is None
            else self.runtime_name,
            personal_harnesses=self.personal_harnesses,
            repository_grants=self.repository_grants,
        )

    async def _queued_team_attempt(
        self, writer: AsyncConnection, parent: ClaimRun
    ) -> QueuedTeamAttempt | None:
        team = self.team
        if (
            team is None
            or self.personal_codex
            or self.sources is None
            or team.namespace_id != parent.namespace_id
            or team.runtime != self.runtime
            or parent.status != "running"
            or parent.deadline_expired_at is not None
            or team.confirmed() is not True
        ):
            return None
        node = node_instance.c
        pending = and_(
            node.status == "pending",
            node.current_attempt_id.is_(None),
            node.attempt_count == 0,
            node.started_at.is_(None),
            node.deadline_expired_at.is_(None),
            ~select(1).where(wait.c.node_instance_id == node.id).exists(),
        )
        siblings = (
            await writer.execute(
                select(node.id, node.node_path, node.kind, pending.label("pending"))
                .where(node.run_id == parent.id, node.kind != "agent")
                .limit(len(KINDS))
            )
        ).all()
        if any(
            sibling.pending is not True
            or not is_identifier(sibling.id)
            or not is_node_path(sibling.node_path)
            for sibling in siblings
        ):
            return None
        if (
            siblings
            and not (len(siblings) == 1 and siblings[0].kind == "human_input")
            and not (
                team.checked_reviews
                and {entry.node_path: entry.kind for entry in siblings}
                == {key: kind for key, kind in KINDS.items() if kind != "agent"}
            )
        ):
            return None
        successors = tuple((entry.id, entry.node_path) for entry in siblings)
        other_nodes = (
            select(1).where(node.run_id == parent.id).limit(1).offset(1 + len(siblings))
        )
        waiting = select(1).where(
            wait.c.node_instance_id == node.id, wait.c.status == "open"
        )
        candidate = (
            select(node.id, node.node_path, node.current_attempt_id)
            .join(run, node.run_id == run.c.id)
            .where(
                run.c.id == parent.id,
                run.c.finished_at.is_(None),
                ~other_nodes.exists(),
                ~waiting.exists(),
                node.kind == "agent",
                node.status == "queued",
                node.attempt_count == 1,
                node.started_at.is_(None),
                node.deadline_expired_at.is_(None),
                func.octet_length(node.current_attempt_id) <= 4 * IDENTIFIER_LENGTH,
            )
        )
        with await writer.execute(candidate) as result:
            row = result.one_or_none()
        if (
            row is None
            or not all(
                type(value) is str and is_identifier(value)
                for value in (row.id, row.current_attempt_id)
            )
            or not is_node_path(row.node_path)
            or (len(successors) > 1 and row.node_path != "classify")
        ):
            return None
        admission = await read_claim_source_admission(
            writer, row.current_attempt_id, self.sources
        )
        if admission is None:
            return None
        revision, sizes = admission
        if revision != 1 or any(pair != (0, 0) for pair in sizes[1:]):
            return None
        try:
            if not await team.available_for(writer, parent.namespace_id, lock=True):
                return None
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == "55P03":
                raise GraphAccountRejected() from None
            raise
        return QueuedTeamAttempt(
            team, row.id, row.node_path, row.current_attempt_id, successors
        )

    async def _parent(self, reader: AsyncConnection, run_id: str) -> ClaimRun | None:
        try:
            row = await claim_record(
                reader, ClaimRun, run, run.c.id == run_id, self.limits.parent_bytes
            )
        except ValueError:
            return None
        if row is not None and all(
            map(is_identifier, (row.namespace_id, row.graph_id, row.graph_version_id))
        ):
            return row
        return None

    async def _require_recovered(
        self, writer: AsyncConnection, attempt_id: str | None, startup: bool
    ) -> None:
        if (
            startup
            and await writer.scalar(
                select(attempt.c.id).where(
                    attempt.c.id == attempt_id,
                    literal_column(LEASE_ROWS),
                    attempt.c.lease_until <= normalise_timestamp(self.clock()),
                )
            )
            is not None
        ):
            raise ExpiryFailed()

    async def _apply(
        self,
        run_id: str,
        deadline: float,
        stopped: Callable[[], bool],
        *,
        attempt_id: str | None = None,
        lease: bool = False,
        startup: bool = False,
        observed_at: datetime | None = None,
        event_wait: str | None = None,
        publication_pending: bool = False,
    ) -> bool:
        if stopped() or not is_identifier(run_id):
            return False
        timer = asyncio.timeout_at(deadline)
        try:
            async with (
                self.database.transaction(admission_deadline=deadline) as writer,
                timer,
            ):
                locks = TransitionLocks(writer)
                if stopped():
                    return False
                if not await locks.acquire_run(run_id, wait=startup):
                    return False
                parent = await self._parent(writer, run_id)
                if parent is None:
                    await self._require_recovered(writer, attempt_id, startup)
                    return False
                if publication_pending and parent.status == "succeeded":
                    return False
                scope = GraphResourceScope(
                    parent.namespace_id, parent.graph_id, parent.graph_version_id
                )
                context = ExpiryContext(
                    writer,
                    locks,
                    scope,
                    run_id,
                    self.clock,
                    self.identifiers,
                    self.limits,
                    self.attempt_bytes,
                )
                if event_wait is not None:
                    if stopped() or parent.status != "running":
                        return False
                    return await activate_wait_event(context, event_wait)
                cancelled_early = (
                    parent.status == "cancelled"
                    and parent.started_at is None
                    and attempt_id is None
                    and observed_at is None
                )
                queued = None
                review = False
                if not lease:
                    if (
                        self.team is not None
                        and self.team.namespace_id == scope.namespace_id
                        and parent.status == "running"
                        and attempt_id is None
                        and observed_at is None
                    ):
                        review = (
                            await writer.scalar(
                                select(1)
                                .where(
                                    node_instance.c.run_id == run_id,
                                    node_instance.c.kind == "human_input",
                                    node_instance.c.status == "waiting",
                                )
                                .limit(1)
                            )
                            is not None
                        )
                    profile = self._profile()
                    if (
                        not cancelled_early
                        and not review
                        and not await _admitted_nodes(writer, run_id, profile)
                    ):
                        return False
                    compatible = None
                    if profile.configured:
                        closing = profile.personal_codex and (
                            parent.status in ("succeeded", "failed", "cancelled")
                            or parent.deadline_expired_at is not None
                            or observed_at is not None
                        )
                        compatible = await _compatible_graph(
                            writer, scope, profile, recorded_routes=closing
                        )
                        if compatible is None:
                            return False
                    scopes = (
                        Scope(ScopeKind.GLOBAL),
                        Scope(ScopeKind.NAMESPACE, (scope.namespace_id,)),
                        Scope(ScopeKind.GRAPH, (scope.graph_id,)),
                        Scope(ScopeKind.RUNTIME, (self.runtime,)),
                    )
                    await locks.acquire_scopes(scopes, deadline=deadline)
                    if not review and attempt_id is None and observed_at is None:
                        if (
                            compatible is not None
                            and profile.personal_codex
                            and parent.status == "running"
                            and parent.deadline_expired_at is None
                            and not stopped()
                            and await reconcile_mapped_routes(
                                context, compatible[0], compatible[1].graph
                            )
                        ):
                            return True
                        queued = await self._queued_team_attempt(writer, parent)
                if stopped():
                    return False
                if cancelled_early:
                    try:
                        saved = await read_pending_state(
                            writer, parent.namespace_id, parent.graph_id, run_id
                        )
                    except ValueError:
                        return False
                    if saved and saved.outcome() is CancellationOutcome.UNCHANGED:
                        await writer.execute(
                            update(run)
                            .where(run.c.id == run_id, run.c.needs_scheduling)
                            .values(needs_scheduling=False)
                        )
                    return False
                if review:
                    if await expire_repair_review(context):
                        return await self._settle(context, parent, None)
                    return await resolve_review(context) == "expired"
                if attempt_id is not None:
                    if lease:
                        recovered = await recover_expired_lease(context, attempt_id)
                        if not recovered:
                            await self._require_recovered(writer, attempt_id, startup)
                        return recovered
                    return parent.deadline_expired_at is None and (
                        await observe_attempt_expiry(context, attempt_id)
                        is ExpiryState.EXPIRED
                    )
                if observed_at is not None:
                    if parent.status != "running":
                        return False
                    if parent.deadline_expired_at is None:
                        await record_run_expiry(context, observed_at)
                return await self._settle(context, parent, queued)
        except (BoundApprovalError, GraphAccountRejected, StaleReview):
            return False
        except (ScopeDeadlineExpired, DatabaseWriterRejected, TimeoutError) as error:
            if (
                startup
                or (
                    isinstance(error, DatabaseWriterRejected)
                    and error.reason is not DatabaseWriterFailure.DEADLINE
                )
                or (isinstance(error, TimeoutError) and not timer.expired())
            ):
                raise
            return False

    async def attempt(
        self,
        attempt_id: str,
        run_id: str,
        *,
        lease: bool,
        deadline: float,
        stopped: Callable[[], bool],
        startup: bool = False,
    ) -> bool:
        return is_identifier(attempt_id) and await self._apply(
            run_id,
            deadline,
            stopped,
            attempt_id=attempt_id,
            lease=lease,
            startup=startup,
        )

    async def expire_running(
        self, run_id: str, *, deadline: float, stopped: Callable[[], bool]
    ) -> bool:
        if stopped() or not is_identifier(run_id):
            return False
        try:
            async with self.database.read_snapshot(deadline=deadline) as reader:
                parent = await self._parent(reader, run_id)
                if parent is None:
                    return False
                scope = GraphResourceScope(
                    parent.namespace_id, parent.graph_id, parent.graph_version_id
                )
                saved = await read_expiry_run_source(reader, scope, run_id, self.limits)
                if saved is None:
                    return False
                now = normalise_timestamp(self.clock())
                due = await due_wait_event(
                    reader, run_id, None if saved.due_at(now) else now
                )
        except DatabaseSnapshotRejected as error:
            if error.reason is not DatabaseSnapshotFailure.DEADLINE:
                raise
            return False
        if due is not None:
            return await self._apply(run_id, deadline, stopped, event_wait=due)
        if not saved.due_at(now):
            return False
        return await self._apply(run_id, deadline, stopped, observed_at=now)

    async def _settle(
        self, context: ExpiryContext, parent: ClaimRun, queued: QueuedTeamAttempt | None
    ) -> bool:
        state = await settle_run(context, queued=queued)
        if state is RunSettlementState.UNCHANGED and parent.status in (
            "succeeded",
            "failed",
            "cancelled",
        ):
            await retire_scheduling_mark(context)
        if state is RunSettlementState.EXPIRED:
            candidate = await context.connection.scalar(
                select(attempt.c.id)
                .join(node_instance, attempt.c.node_instance_id == node_instance.c.id)
                .where(
                    node_instance.c.run_id == context.run_id,
                    attempt.c.runtime == self.runtime,
                    attempt.c.status == "created",
                    attempt.c.desired_state == "cancel",
                    func.octet_length(attempt.c.id) <= 4 * IDENTIFIER_LENGTH,
                )
            )
            if type(candidate) is str and is_identifier(candidate):
                await close_undispatched_attempt(context, candidate)
        return state in (RunSettlementState.EXPIRED, RunSettlementState.SETTLED)

    async def settle_marked(
        self, run_id: str, *, deadline: float, stopped: Callable[[], bool]
    ) -> bool:
        team = self.team
        publication_pending = False
        if (
            team is not None
            and team.publication is not None
            and team.namespace_id == team.publication.grant.namespace_id
            and is_identifier(run_id)
        ):
            try:
                result = await team.publication.advance(
                    self.database, run_id, self.clock, deadline, stopped
                )
            except (
                BoundApprovalError,
                DatabaseSnapshotRejected,
                DatabaseWriterRejected,
                ScopeDeadlineExpired,
                TimeoutError,
            ):
                return False
            except (PublisherRefused, ValidationError):
                result = None
            if isinstance(result, bool):
                return result
            publication_pending = result == "pending"
        if (
            team is not None
            and team.repair is not None
            and team.repair.publisher is not None
            and team.namespace_id is not None
            and is_identifier(run_id)
        ):
            try:
                progress = await advance_publication(
                    self.database,
                    team.namespace_id,
                    run_id,
                    team.repair,
                    self.clock,
                    deadline,
                    stopped,
                )
            except (
                BoundApprovalError,
                DatabaseWriterRejected,
                ScopeDeadlineExpired,
                TimeoutError,
                ValidationError,
            ):
                return False
            if progress is not None:
                return progress
        return await self._apply(
            run_id, deadline, stopped, publication_pending=publication_pending
        )
