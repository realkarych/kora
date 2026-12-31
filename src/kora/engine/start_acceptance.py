import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import partial
from typing import Never, Self

from sqlalchemy import insert, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.cron import DueCron
from kora.db.graph_state import select_rotation
from kora.db.graph_value_json import GraphValueRejected
from kora.db.identifiers import IdentifierGenerator
from kora.db.maintenance import NativeReadExpired, NativeReadUnavailable
from kora.db.tables import (
    eval_job,
    eval_plan,
    event,
    experiment,
    graph_protection,
    graph_version,
    inbound_event,
    run,
    run_inputs,
)
from kora.db.team_authentication import TeamDirectory
from kora.db.transactions import raise_private_metadata_error, writer_transaction
from kora.db.types import normalise_timestamp
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import acquire_graph_snapshot
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT, TransitionLocks
from kora.engine.promotion_admission import record_manual_promotion_admission
from kora.engine.run_input_values import encode_run_input_value
from kora.engine.run_promotion_read import INPUT_SENTINEL
from kora.engine.start_capacity import (
    CapacityOutcome,
    StartCapacity,
    check_manual_start_capacity,
    manual_start_scopes,
)
from kora.engine.start_facts import (
    InstallationRefusal,
    ManualStartFacts,
    SelectedStartVersion,
    StartFactsResult,
    StartRefusal,
)
from kora.engine.start_preparation import StartPreparationLimits
from kora.engine.start_records import (
    AcceptedStart,
    PreparedManualStartRequest,
    SkippedStart,
    StartOrigin,
    StartOutcome,
    StartReceipt,
    StartRecordRejected,
    start_receipt_document,
)
from kora.engine.start_replay import (
    ManualStartCandidate,
    ReplayOutcome,
    StartReadFailed,
    StartReplay,
    raise_start_read_failure,
    read_manual_start_candidate,
    recheck_locked_manual_start_receipt,
    recheck_locked_manual_start_version,
)
from kora.engine.team_execution import TeamExecution
from kora.engine.webhook_start import WebhookStart, matches_webhook_key
from kora.ir.json import JsonObject
from kora.ir.parameter_issue import ParameterIssue
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import clear_exception_details, raise_safe
from kora.protocols.authentication import Principal
from kora.protocols.publisher import PublisherRefused

COMPLETED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.start_acceptance.completed",
        COMPONENT,
        Level.DEBUG,
        "manual start acceptance completed",
        {"outcome": FieldKind.STRING},
    )
)

SNAPSHOT_READ_FAILURES: tuple[type[BaseException], ...] = (
    asyncio.CancelledError,
    GraphValueRejected,
    NativeReadExpired,
    NativeReadUnavailable,
    StartReadFailed,
    StartRecordRejected,
)


class AcceptanceOutcome(StrEnum):
    ACCEPTED = "accepted"
    SKIPPED = "skipped"
    REPLAYED = "replayed"
    MISMATCHED = "mismatched"
    REFUSED = "refused"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"
    FULL = "full"
    STALE = "stale"
    READ_EXPIRED = "read_expired"
    SELECTION_BUSY = "selection_busy"
    RETENTION_UNAVAILABLE = "retention_unavailable"


@dataclass(frozen=True, slots=True)
class StartAcceptance:
    outcome: AcceptanceOutcome
    response: StartOutcome | None = None
    limit: int | None = None
    used: int | None = None


class StartAcceptanceFailed(RuntimeError):
    def __init__(self) -> None:
        super().__init__("the manual start acceptance failed")


REPLAYS: dict[ReplayOutcome, AcceptanceOutcome] = {
    ReplayOutcome.MATCHED: AcceptanceOutcome.REPLAYED,
    ReplayOutcome.MISMATCHED: AcceptanceOutcome.MISMATCHED,
    ReplayOutcome.REFUSED: AcceptanceOutcome.REFUSED,
}
CAPACITY_REFUSALS: dict[CapacityOutcome, AcceptanceOutcome] = {
    CapacityOutcome.REFUSED: AcceptanceOutcome.REFUSED,
    CapacityOutcome.FULL: AcceptanceOutcome.FULL,
    CapacityOutcome.RETENTION_UNAVAILABLE: AcceptanceOutcome.RETENTION_UNAVAILABLE,
}


def _completed(
    result: StartAcceptance, team: TeamExecution | None = None
) -> StartAcceptance:
    if (
        result.response is not None
        and team is not None
        and team.confirmed() is not True
    ):
        result = StartAcceptance(AcceptanceOutcome.REFUSED)
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(COMPLETED, outcome=result.outcome.value)
    return result


def _replayed(replay: StartReplay) -> StartAcceptance:
    return StartAcceptance(REPLAYS[replay.outcome], replay.response)


_START_CANDIDATE = object()


class StartCandidate:
    __slots__ = (
        "namespace_id",
        "graph_id",
        "version_id",
        "_request_digest",
        "original",
    )
    namespace_id: str
    graph_id: str
    version_id: str
    _request_digest: str
    original: ManualStartCandidate

    def __new__(
        cls,
        issuer: object,
        request: PreparedManualStartRequest,
        original: ManualStartCandidate,
    ) -> Self:
        if issuer is not _START_CANDIDATE:
            del issuer, request, original
            raise TypeError("a manual start candidate requires the selection read")
        if original.version_id is None:
            raise StartRecordRejected()
        identity = request.identity
        candidate = super().__new__(cls)
        for name, value in (
            ("namespace_id", identity.namespace_id),
            ("graph_id", identity.graph_id),
            ("version_id", original.version_id),
            ("original", original),
            ("_request_digest", identity.request_digest),
        ):
            object.__setattr__(candidate, name, value)
        return candidate

    def belongs_to(self, request: PreparedManualStartRequest) -> bool:
        identity = request.identity
        return (identity.namespace_id, identity.graph_id, identity.request_digest) == (
            self.namespace_id,
            self.graph_id,
            self._request_digest,
        )

    def __setattr__(self, name: str, value: object) -> Never:
        raise AttributeError("a manual start candidate is immutable")

    def __delattr__(self, name: str) -> Never:
        raise AttributeError("a manual start candidate is immutable")

    def __getstate__(self) -> Never:
        raise TypeError("a manual start candidate requires explicit access")


def _snapshot_refusal(error: DatabaseSnapshotRejected) -> StartAcceptance:
    expired = error.reason is DatabaseSnapshotFailure.DEADLINE
    clear_exception_details(error)
    if expired:
        return StartAcceptance(AcceptanceOutcome.READ_EXPIRED)
    del error
    raise_private_metadata_error(StartReadFailed())


def _require_profile(team: TeamExecution) -> None:
    if team.confirmed() is not True:
        raise GraphAccountRejected()


@dataclass(frozen=True, slots=True, repr=False)
class BrowserStart:
    owner: str
    session_id: str
    active: Callable[[], bool]

    def valid(self, principal: Principal) -> bool:
        return (
            principal.owner == self.owner
            and principal.token_id == self.session_id
            and self.active() is True
        )

    def require(self, principal: Principal) -> None:
        if not self.valid(principal):
            raise GraphAccountRejected()


async def _require_operator(
    connection: AsyncConnection,
    principal: Principal,
    namespace_id: str,
    team: TeamExecution,
    clock: Callable[[], datetime] | None,
    *,
    lock: bool,
    browser: BrowserStart | None,
) -> None:
    if clock is None or not principal.team_grants:
        raise GraphAccountRejected()
    directory = TeamDirectory()
    if browser is None:
        allowed = await directory.permits_mutation(
            connection,
            principal.owner,
            principal.token_id,
            namespace_id,
            "operator",
            clock,
            lock=lock,
        )
    else:
        allowed = browser.valid(principal) and await directory.permits_browser_start(
            connection, principal.owner, namespace_id, lock=lock
        )
    if not allowed:
        raise GraphAccountRejected()
    _require_profile(team)


async def _require_replay_account(
    connection: AsyncConnection,
    request: PreparedManualStartRequest,
    replay: StartReplay,
    *,
    lock: bool,
) -> None:
    accounts = GraphAccounts()
    identity = request.identity
    if isinstance(replay.response, AcceptedStart):
        check = accounts.guard_claim if lock else accounts.require_current
        await check(
            connection, identity.namespace_id, identity.graph_id, replay.response.run_id
        )
    elif isinstance(replay.response, SkippedStart):
        await accounts.require_for_skip(
            connection, identity.namespace_id, identity.graph_id, lock=lock
        )


def _webhook_allowed(
    request: PreparedManualStartRequest,
    principal: Principal,
    binding_id: str,
    key: str,
    team: TeamExecution | None,
) -> bool:
    if request.allow_unenforced_secrets or not matches_webhook_key(key, binding_id):
        return False
    plan = team.repair if team is not None else None
    if (
        plan is not None
        and plan.label is not None
        and binding_id == plan.label.binding_id
    ):
        return (
            principal.kind == "user"
            and request.graph_version_id == plan.version_id
            and plan.admits(binding_id, principal.owner, key)
        )
    return request.graph_version_id is None


async def _require_webhook(
    connection: AsyncConnection,
    principal: Principal,
    request: PreparedManualStartRequest,
    key: str,
    webhook: WebhookStart,
    team: TeamExecution | None,
    *,
    lock: bool,
) -> None:
    if not _webhook_allowed(request, principal, webhook.binding_id, key, team):
        raise GraphAccountRejected()
    await webhook.authorize(connection, lock)
    if team is not None:
        _require_profile(team)
        identity = request.identity
        await GraphAccounts().require_for_skip(
            connection, identity.namespace_id, identity.graph_id, lock=lock
        )


async def select_manual_start(
    database: Database,
    principal: Principal,
    request: PreparedManualStartRequest,
    key: str,
    *,
    deadline: float,
    team: TeamExecution | None = None,
    clock: Callable[[], datetime] | None = None,
    browser: BrowserStart | None = None,
    webhook: WebhookStart | None = None,
) -> StartAcceptance | StartCandidate:
    if key.startswith(("evaluation ", "experiment ")):
        return _completed(StartAcceptance(AcceptanceOutcome.REFUSED))
    if browser is not None and (
        webhook is not None or team is None or not browser.valid(principal)
    ):
        return _completed(StartAcceptance(AcceptanceOutcome.REFUSED))
    if (
        webhook is None
        and team is not None
        and team.repair is not None
        and team.repair.label is not None
        and request.graph_version_id == team.repair.version_id
    ):
        return _completed(StartAcceptance(AcceptanceOutcome.REFUSED))
    candidate: ManualStartCandidate | None = None
    try:
        try:
            async with database.read_snapshot(deadline=deadline) as connection:
                try:
                    if webhook is not None:
                        await _require_webhook(
                            connection,
                            principal,
                            request,
                            key,
                            webhook,
                            team,
                            lock=False,
                        )
                    candidate = await read_manual_start_candidate(
                        connection,
                        principal,
                        request,
                        key,
                        webhook_id=None if webhook is None else webhook.binding_id,
                    )
                    if team is not None and (
                        webhook is not None
                        or candidate.replay.outcome is not ReplayOutcome.ABSENT
                    ):
                        if webhook is None:
                            await _require_operator(
                                connection,
                                principal,
                                request.identity.namespace_id,
                                team,
                                clock,
                                lock=False,
                                browser=browser,
                            )
                        if not await team.available_for(
                            connection, request.identity.namespace_id, lock=False
                        ):
                            raise GraphAccountRejected()
                        await _require_replay_account(
                            connection, request, candidate.replay, lock=False
                        )
                        if browser is not None:
                            browser.require(principal)
                except GraphAccountRejected:
                    return _completed(StartAcceptance(AcceptanceOutcome.REFUSED))
                except SNAPSHOT_READ_FAILURES as error:
                    clear_exception_details(error)
                    raise
        except DatabaseSnapshotRejected as error:
            return _snapshot_refusal(error)
        replay = candidate.replay
        if replay.outcome is not ReplayOutcome.ABSENT:
            if webhook is not None and replay.outcome is not ReplayOutcome.REFUSED:
                return _replayed(replay)
            return _completed(_replayed(replay), team)
        if candidate.version_id is None:
            return _completed(StartAcceptance(AcceptanceOutcome.MISSING))
        return StartCandidate(_START_CANDIDATE, request, candidate)
    finally:
        del candidate, principal, request, key


class StartReads:
    def __init__(self) -> None:
        self._in_flight = 0

    @contextmanager
    def reserve(self, capacity: int) -> Generator[bool, None, None]:
        if self._in_flight >= capacity:
            yield False
            return
        self._in_flight += 1
        try:
            yield True
        finally:
            self._in_flight -= 1


class ManualStartSelection:
    def __init__(
        self,
        database: Database,
        team: TeamExecution | None = None,
        clock: Callable[[], datetime] | None = None,
        *,
        reads: StartReads | None = None,
    ) -> None:
        self.database: Database = database
        self.team = team
        self.clock = clock
        self._capacity: int = database.snapshot_capacity
        self._reads = reads if reads is not None else StartReads()

    async def select(
        self,
        principal: Principal,
        request: PreparedManualStartRequest,
        key: str,
        *,
        deadline: float,
        browser: BrowserStart | None = None,
        webhook: WebhookStart | None = None,
    ) -> StartAcceptance | StartCandidate:
        if self._capacity == 0:
            return StartAcceptance(AcceptanceOutcome.UNAVAILABLE)
        with self._reads.reserve(self._capacity) as admitted:
            if not admitted:
                return StartAcceptance(AcceptanceOutcome.SELECTION_BUSY)
            return await select_manual_start(
                self.database,
                principal,
                request,
                key,
                deadline=deadline,
                team=self.team,
                clock=self.clock,
                browser=browser,
                webhook=webhook,
            )


async def _read_acquisition(
    connection: AsyncConnection,
    candidate: StartCandidate,
    limits: StartPreparationLimits,
) -> StartAcceptance | SelectedStartVersion:
    status = await connection.scalar(
        select(graph_version.c.status).where(graph_version.c.id == candidate.version_id)
    )
    if status == "trial":
        return StartAcceptance(AcceptanceOutcome.MISSING)
    if status != "active":
        return StartAcceptance(AcceptanceOutcome.UNAVAILABLE)
    acquired = await acquire_graph_snapshot(
        connection,
        GraphResourceScope(
            candidate.namespace_id, candidate.graph_id, candidate.version_id
        ),
        limits.snapshot,
    )
    return SelectedStartVersion(
        candidate.namespace_id,
        candidate.graph_id,
        candidate.version_id,
        acquired,
        candidate.original,
    )


async def _acquire(
    connection: AsyncConnection,
    candidate: StartCandidate,
    limits: StartPreparationLimits,
) -> StartAcceptance | SelectedStartVersion:
    try:
        return await _read_acquisition(connection, candidate, limits)
    except SQLAlchemyError as error:
        raise_start_read_failure(connection, error)
    except GraphValueRejected as rejection:
        reason = rejection.reason
        clear_exception_details(rejection)
        raise_safe(GraphValueRejected(reason))
    finally:
        del connection, candidate, limits


async def acquire_manual_start(
    database: Database,
    request: PreparedManualStartRequest,
    candidate: StartCandidate,
    *,
    limits: StartPreparationLimits,
    deadline: float,
) -> StartAcceptance | SelectedStartVersion:
    if not candidate.belongs_to(request):
        raise_safe(StartRecordRejected())
    del request
    limits.admit()
    acquired: StartAcceptance | SelectedStartVersion | None = None
    try:
        try:
            async with database.read_snapshot(deadline=deadline) as connection:
                try:
                    acquired = await _acquire(connection, candidate, limits)
                except SNAPSHOT_READ_FAILURES as error:
                    clear_exception_details(error)
                    raise
                finally:
                    del candidate
        except DatabaseSnapshotRejected as error:
            return _snapshot_refusal(error)
        if isinstance(acquired, StartAcceptance):
            return _completed(acquired)
        return acquired
    finally:
        del acquired


@dataclass(frozen=True, slots=True)
class StartWrite:
    principal: Principal
    request: PreparedManualStartRequest
    key: str
    facts: ManualStartFacts
    run_id: str
    at: datetime
    cron: DueCron | None = None
    webhook_id: str | None = None
    evaluation: tuple[str, int] | None = None
    experiment: tuple[str, int] | None = None

    def origin(self) -> StartOrigin:
        if self.webhook_id is None:
            return StartOrigin(kind="manual" if self.cron is None else "cron")
        if self.cron is not None or not _webhook_allowed(
            self.request, self.principal, self.webhook_id, self.key, self.facts.team
        ):
            raise StartRecordRejected()
        return StartOrigin(kind="webhook", binding_id=self.webhook_id)


def _response(
    acceptance: StartWrite, capacity: StartCapacity
) -> AcceptedStart | SkippedStart:
    if capacity.outcome is CapacityOutcome.ROOM:
        return AcceptedStart(
            outcome="accepted",
            run_id=acceptance.run_id,
            graph_version_id=acceptance.facts.pin.version_id,
            status="pending",
        )
    if capacity.outcome is CapacityOutcome.SKIPPED:
        return SkippedStart(outcome="skipped", reason="overlap", run_id=None)
    raise StartRecordRejected()


def _receipt_values(
    acceptance: StartWrite, response: StartOutcome, receipt_id: str, origin: StartOrigin
) -> dict[str, object]:
    identity = acceptance.request.identity
    receipt = StartReceipt(
        version=1,
        kind=origin.kind,
        binding_id=origin.binding_id,
        namespace_id=identity.namespace_id,
        graph_id=identity.graph_id,
        request_digest=identity.request_digest,
        response=response,
    )
    return {
        "id": receipt_id,
        "namespace_id": identity.namespace_id,
        "name": f"kora.start:{identity.graph_id}",
        "idempotency_key": acceptance.key,
        "payload": {},
        "auth_kind": {"manual": "bearer", "cron": "internal", "webhook": "hmac"}[
            origin.kind
        ],
        "nonce": None,
        "received_at": acceptance.at,
        "consumed_by": [],
        "start_outcome": start_receipt_document(receipt),
        "created_at": acceptance.at,
        "updated_at": acceptance.at,
    }


def _run_values(
    acceptance: StartWrite, capacity: StartCapacity, trigger: JsonObject
) -> dict[str, object]:
    facts, retention = acceptance.facts, capacity.retention
    if retention is None:
        raise StartRecordRejected()
    return {
        "id": acceptance.run_id,
        "namespace_id": facts.namespace_id,
        "graph_id": facts.pin.graph_id,
        "graph_version_id": facts.pin.version_id,
        "rerun_of_run_id": None,
        "idempotency_key": acceptance.key,
        "target_key": None,
        "target_held_since": None,
        "params": INPUT_SENTINEL,
        "cel_params_projection": INPUT_SENTINEL,
        "allow_unenforced_secrets": acceptance.request.allow_unenforced_secrets,
        "status": "pending",
        "needs_scheduling": True,
        "trigger": trigger,
        "limits": {} if facts.timeout is None else {"timeout": facts.timeout},
        "retention": retention.to_json(),
        "retention_version": 1,
        "started_at": None,
        "deadline_expired_at": None,
        "finished_at": None,
        "created_at": acceptance.at,
        "updated_at": acceptance.at,
        "input_encoding_version": 1,
    }


def _timeline(
    acceptance: StartWrite,
    response: StartOutcome,
    trigger: JsonObject,
    event_id: str,
) -> dict[str, object]:
    identity, principal = acceptance.request.identity, acceptance.principal
    payload: JsonObject = (
        {
            "trigger": trigger,
            "graph_version": acceptance.facts.pin.version_id,
            "rerun_of": None,
        }
        if isinstance(response, AcceptedStart)
        else {
            "graph_id": identity.graph_id,
            "occurrence_key": trigger["occurrence_key"],
            "request_digest": identity.request_digest,
            "reason": "overlap",
        }
    )
    if acceptance.cron is not None:
        payload["graph_version"] = acceptance.facts.pin.version_id
        payload["binding_id"] = acceptance.cron.binding_id
        payload["scheduled_at"] = acceptance.cron.fire_at.isoformat()
    if acceptance.webhook_id is not None and isinstance(response, SkippedStart):
        payload["graph_version"] = acceptance.facts.pin.version_id
        payload["binding_id"] = acceptance.webhook_id
    return {
        "id": event_id,
        "namespace_id": identity.namespace_id,
        "run_id": response.run_id,
        "node_instance_id": None,
        "attempt_id": None,
        "kind": "run.created"
        if isinstance(response, AcceptedStart)
        else "trigger.skipped",
        "actor": {
            "kind": "user",
            "owner": principal.owner,
            "token_id": principal.token_id,
        },
        "payload": payload,
        "at": acceptance.at,
        "created_at": acceptance.at,
        "updated_at": acceptance.at,
    }


async def active_start_version(
    connection: AsyncConnection, pin: GraphVersionPin
) -> bool:
    version = graph_version.c
    statement = (
        select(version.id)
        .where(
            version.id == pin.version_id,
            version.graph_id == pin.graph_id,
            version.status == "active",
            version.execution_contract_digest == pin.execution_contract_digest,
        )
        .with_for_update(read=True)
    )
    return await connection.scalar(statement) == pin.version_id


async def evaluation_start_version(
    connection: AsyncConnection, acceptance: StartWrite
) -> bool:
    pin = acceptance.facts.pin
    plan = eval_plan.c
    version = graph_version.c
    if acceptance.experiment is not None and acceptance.evaluation is None:
        identity, slot = acceptance.experiment
        authorized = select(experiment.c.id).where(
            experiment.c.graph_id == pin.graph_id,
            experiment.c.id == identity,
            experiment.c.state == "open",
            experiment.c.assigned == slot,
        ).exists() & (plan.state == "finished")
        kind, limit = "experiment", 48
    elif acceptance.evaluation is not None and acceptance.experiment is None:
        identity, slot = acceptance.evaluation
        authorized = select(eval_job.c.plan_id).where(
            eval_job.c.graph_id == pin.graph_id, eval_job.c.plan_id == identity
        ).exists() & (plan.state == "running")
        kind, limit = "evaluation", 16
    else:
        return False
    if (
        acceptance.origin().kind != "manual"
        or not 0 <= slot < limit
        or acceptance.key != f"{kind} ev_{identity} {slot}"
    ):
        return False
    return (
        await connection.scalar(
            select(version.id)
            .select_from(
                graph_version.join(eval_plan, plan.graph_id == version.graph_id)
            )
            .where(
                plan.graph_id == pin.graph_id,
                authorized,
                plan.id == identity,
                version.id == pin.version_id,
                version.execution_contract_digest == pin.execution_contract_digest,
                ((version.status == "trial") & (plan.trial_id == version.id))
                | (
                    (version.status == "active")
                    & (
                        version.id
                        == select(graph_protection.c.baseline_id)
                        .where(
                            graph_protection.c.revision == plan.revision,
                            graph_protection.c.graph_id == pin.graph_id,
                            graph_protection.c.enabled.is_(True),
                        )
                        .scalar_subquery()
                    )
                ),
            )
            .with_for_update(read=True)
        )
        == pin.version_id
    )


async def accept_locked_start(
    connection: AsyncConnection,
    locks: TransitionLocks,
    acceptance: StartWrite,
    identifiers: IdentifierGenerator,
    *,
    event_id: str | None = None,
) -> StartAcceptance:
    facts = acceptance.facts
    due = acceptance.cron
    if due is not None and (
        due.namespace_id != facts.namespace_id
        or due.graph_id != facts.pin.graph_id
        or acceptance.request.graph_version_id != facts.pin.version_id
        or acceptance.request.allow_unenforced_secrets
        or due.key(facts.pin.version_id) != acceptance.key
    ):
        raise StartRecordRejected()
    if not facts.belongs_to(acceptance.request, acceptance.key):
        raise StartRecordRejected()
    origin = acceptance.origin()
    pilot = (
        acceptance.evaluation is not None
        or acceptance.experiment is not None
        or acceptance.key.startswith(("evaluation ", "experiment "))
    )
    if pilot:
        if (
            facts.team is None
            or facts.team.harness != "codex"
            or facts.team.recorded_profile is None
            or acceptance.request.graph_version_id != facts.pin.version_id
            or not await evaluation_start_version(connection, acceptance)
        ):
            return StartAcceptance(AcceptanceOutcome.UNAVAILABLE)
    recheck = await recheck_locked_manual_start_version(
        connection,
        locks,
        acceptance.principal,
        acceptance.request,
        acceptance.key,
        acceptance.run_id,
        facts.pin.version_id,
        webhook_id=acceptance.webhook_id,
    )
    if recheck.replay.outcome is not ReplayOutcome.ABSENT:
        if facts.team is not None:
            await _require_replay_account(
                connection, acceptance.request, recheck.replay, lock=True
            )
        return _replayed(recheck.replay)
    if not recheck.version_matches:
        return StartAcceptance(AcceptanceOutcome.STALE)
    if not pilot and not await active_start_version(connection, facts.pin):
        return StartAcceptance(AcceptanceOutcome.UNAVAILABLE)
    plan = facts.team.publication if facts.team is not None else None
    if plan is not None and plan.grant.graph_version_id == facts.pin.version_id:
        if (
            plan.grant.namespace_id != facts.namespace_id
            or plan.grant.graph_id != facts.pin.graph_id
        ):
            return StartAcceptance(AcceptanceOutcome.REFUSED)
        try:
            await plan.check(connection)
        except PublisherRefused:
            return StartAcceptance(AcceptanceOutcome.REFUSED)
    overlap = facts.webhook_overlap if origin.kind == "webhook" else facts.overlap
    capacity = await check_manual_start_capacity(
        connection,
        locks,
        acceptance.principal,
        facts.namespace_id,
        facts.pin.graph_id,
        acceptance.run_id,
        overlap,
        graph_retention=facts.retention,
        team=facts.team,
    )
    refusal = CAPACITY_REFUSALS.get(capacity.outcome)
    if refusal is not None:
        return StartAcceptance(refusal, None, capacity.limit, capacity.used)
    response = _response(acceptance, capacity)
    receipt_id = identifiers.new()
    event_id = identifiers.new() if event_id is None else event_id
    trigger: JsonObject = {
        **origin.model_dump(mode="json"),
        "overlap": overlap,
        "occurrence_key": receipt_id,
    }
    receipt_values = _receipt_values(acceptance, response, receipt_id, origin)
    locks.require_connection(connection)
    if isinstance(response, AcceptedStart):
        run_values = _run_values(acceptance, capacity, trigger)
        if facts.team is None:
            await connection.execute(insert(run).values(**run_values))
        else:
            await GraphAccounts().insert_run(connection, run_values)
        params = acceptance.request.parameter_bytes()
        if facts.rotation is not None:
            target = await select_rotation(
                connection,
                facts.namespace_id,
                facts.pin.graph_id,
                facts.rotation,
                acceptance.request.rotation_target_id,
                acceptance.run_id,
                acceptance.at,
            )
            params = encode_run_input_value(
                {
                    **acceptance.request.parameters(),
                    "_rotation": target.model_dump(mode="json"),
                },
                max_bytes=65536,
            )
        await connection.execute(
            insert(run_inputs).values(
                run_id=acceptance.run_id,
                cel_projection=facts.projection,
                params=params,
            )
        )
        await connection.execute(insert(inbound_event).values(**receipt_values))
        await record_manual_promotion_admission(
            connection,
            locks,
            GraphResourceScope(
                facts.namespace_id, facts.pin.graph_id, facts.pin.version_id
            ),
            run_values,
            receipt_values,
        )
    else:
        if facts.team is not None:
            await GraphAccounts().require_for_skip(
                connection, facts.namespace_id, facts.pin.graph_id, lock=True
            )
        await connection.execute(insert(inbound_event).values(**receipt_values))
    await connection.execute(
        insert(event).values(**_timeline(acceptance, response, trigger, event_id))
    )
    outcome = (
        AcceptanceOutcome.ACCEPTED
        if isinstance(response, AcceptedStart)
        else AcceptanceOutcome.SKIPPED
    )
    return StartAcceptance(outcome, response)


@dataclass(frozen=True, slots=True)
class WebhookReplay:
    team: TeamExecution | None


async def commit_manual_start(
    database: Database,
    principal: Principal,
    request: PreparedManualStartRequest,
    key: str,
    facts: ManualStartFacts | WebhookReplay,
    *,
    run_id: str,
    identifiers: IdentifierGenerator,
    at: datetime,
    clock: Callable[[], datetime] | None = None,
    browser: BrowserStart | None = None,
    webhook: WebhookStart | None = None,
) -> StartAcceptance:
    if browser is not None and (facts.team is None or webhook is not None):
        return _completed(StartAcceptance(AcceptanceOutcome.REFUSED))
    identity = request.identity
    webhook_id = None if webhook is None else webhook.binding_id

    async def unit(
        connection: AsyncConnection,
        *,
        principal: Principal,
        request: PreparedManualStartRequest,
        key: str,
        webhook: WebhookStart | None,
    ) -> StartAcceptance:
        locks = TransitionLocks(connection)
        await locks.acquire_run(run_id)
        await locks.acquire_scopes(
            manual_start_scopes(identity.namespace_id, identity.graph_id)
        )
        if facts.team is not None and not await facts.team.available_for(
            connection, identity.namespace_id, lock=True
        ):
            raise GraphAccountRejected()
        if webhook is not None:
            await _require_webhook(
                connection, principal, request, key, webhook, facts.team, lock=True
            )
        elif facts.team is not None:
            await _require_operator(
                connection,
                principal,
                identity.namespace_id,
                facts.team,
                clock,
                lock=True,
                browser=browser,
            )
        if isinstance(facts, WebhookReplay):
            if webhook is None:
                raise GraphAccountRejected()
            replay = await recheck_locked_manual_start_receipt(
                connection,
                locks,
                principal,
                request,
                key,
                run_id,
                webhook_id=webhook_id,
            )
            if replay.outcome is ReplayOutcome.ABSENT:
                raise GraphAccountRejected()
            if facts.team is not None:
                await _require_replay_account(connection, request, replay, lock=True)
            result = _replayed(replay)
        else:
            acceptance = StartWrite(
                principal,
                request,
                key,
                facts,
                run_id,
                normalise_timestamp(at),
                webhook_id=webhook_id,
            )
            result = await accept_locked_start(
                connection, locks, acceptance, identifiers
            )
        if facts.team is not None and (
            result.response is not None or webhook is not None
        ):
            _require_profile(facts.team)
            writer = writer_transaction(connection)
            writer.before_commit(partial(_require_profile, facts.team))
            if browser is not None:
                browser.require(principal)
                writer.before_commit(partial(browser.require, principal))
        return result

    try:
        result = await database.run(
            partial(
                unit, principal=principal, request=request, key=key, webhook=webhook
            )
        )
    except GraphAccountRejected:
        result = StartAcceptance(AcceptanceOutcome.REFUSED)
    except asyncio.CancelledError as error:
        clear_exception_details(error)
        raise
    except (
        SQLAlchemyError,
        ValueError,
        TypeError,
        RecursionError,
        OverflowError,
    ):
        result = None
    finally:
        del principal, request, key, webhook
    if result is None:
        raise_private_metadata_error(StartAcceptanceFailed())
    return _completed(result, facts.team)


StartPreparation = Callable[
    [StartCandidate, float], Awaitable[StartAcceptance | StartFactsResult | None]
]
StartResult = (
    StartAcceptance | StartRefusal | InstallationRefusal | ParameterIssue | None
)
START_ATTEMPTS = 2


async def prepare_start(
    selection: ManualStartSelection,
    principal: Principal,
    request: PreparedManualStartRequest,
    key: str,
    prepare: StartPreparation,
    *,
    deadline: float,
    browser: BrowserStart | None = None,
    webhook: WebhookStart | None = None,
) -> ManualStartFacts | StartResult:
    candidate = await selection.select(
        principal, request, key, deadline=deadline, browser=browser, webhook=webhook
    )
    if isinstance(candidate, StartAcceptance):
        return candidate
    prepared = await prepare(candidate, deadline)
    if not isinstance(prepared, ManualStartFacts):
        return prepared
    team = prepared.team
    if team is not selection.team:
        return StartAcceptance(AcceptanceOutcome.REFUSED)
    if (
        team is not None
        and team.repair is not None
        and team.repair.version_id == prepared.pin.version_id
    ):
        if not team.repair.admits(
            webhook.binding_id if webhook is not None else None, principal.owner, key
        ):
            return StartAcceptance(AcceptanceOutcome.REFUSED)
        try:
            async with selection.database.read_snapshot(deadline=deadline) as reader:
                if webhook is not None:
                    await _require_webhook(
                        reader, principal, request, key, webhook, team, lock=False
                    )
                else:
                    await _require_operator(
                        reader,
                        principal,
                        prepared.namespace_id,
                        team,
                        selection.clock,
                        lock=False,
                        browser=browser,
                    )
                    await GraphAccounts().require_for_skip(
                        reader, prepared.namespace_id, prepared.pin.graph_id, lock=False
                    )
                if not await team.available_for(
                    reader, prepared.namespace_id, lock=False
                ):
                    return StartAcceptance(AcceptanceOutcome.REFUSED)
            async with asyncio.timeout_at(deadline):
                if not await team.repair.reproduce():
                    return StartAcceptance(AcceptanceOutcome.REFUSED)
        except GraphAccountRejected:
            return StartAcceptance(AcceptanceOutcome.REFUSED)
        except DatabaseSnapshotRejected as error:
            return _snapshot_refusal(error)
        except TimeoutError:
            return StartAcceptance(AcceptanceOutcome.READ_EXPIRED)
    return prepared


async def accept_manual_start(
    selection: ManualStartSelection,
    principal: Principal,
    request: PreparedManualStartRequest,
    key: str,
    prepare: StartPreparation,
    *,
    deadline: float,
    identifiers: IdentifierGenerator,
    clock: Callable[[], datetime],
    browser: BrowserStart | None = None,
    webhook: WebhookStart | None = None,
) -> StartResult:
    stale = StartAcceptance(AcceptanceOutcome.STALE)
    for _ in range(START_ATTEMPTS):
        prepared = await prepare_start(
            selection,
            principal,
            request,
            key,
            prepare,
            deadline=deadline,
            browser=browser,
            webhook=webhook,
        )
        if (
            webhook is not None
            and isinstance(prepared, StartAcceptance)
            and prepared.outcome
            in (AcceptanceOutcome.REPLAYED, AcceptanceOutcome.MISMATCHED)
        ):
            prepared = WebhookReplay(selection.team)
        elif not isinstance(prepared, ManualStartFacts):
            return prepared
        committed = await commit_manual_start(
            selection.database,
            principal,
            request,
            key,
            prepared,
            run_id=identifiers.new(),
            identifiers=identifiers,
            at=clock(),
            clock=clock,
            browser=browser,
            webhook=webhook,
        )
        if committed.outcome is not AcceptanceOutcome.STALE:
            return committed
        del prepared
    return stale
