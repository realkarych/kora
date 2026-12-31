import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from pydantic import StrictBool, StrictStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.exchange import COMPONENT
from kora.api.graph_services import GraphServices
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.api.run_trigger_route import manual_start_preparation
from kora.db.connection import DatabaseSnapshotRejected
from kora.db.cron import DueCronSweep, occurrence_key
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.cron import (
    CronChanged,
    CronOccurrence,
    cron_event,
    cron_row,
    current_operator,
    require_profile,
    save_cron,
)
from kora.engine.cron_expr import next_instant
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.locks import (
    ScopeDeadlineExpired,
    TimedScopeLockFailed,
    TransitionLocks,
)
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    StartAcceptance,
    StartResult,
    active_start_version,
    prepare_start,
)
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_facts import ManualStartFacts, StartRefusal
from kora.engine.start_records import (
    PreparedManualStartRequest,
    StoredIdentifier,
    prepare_manual_start_request,
)
from kora.engine.start_replay import StartReadFailed
from kora.ir.json import parse_json_object
from kora.models.errors import WireRecord
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.models.runs import RUN_PREFIX
from kora.models.schedules import (
    Action,
    Occurrence,
    Schedule,
    ScheduleResponse,
    ScheduleView,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.protocols.authentication import Principal
from kora.protocols.identity import Identifier, Sha256
from kora.protocols.time import Clock

DEFERRED = CATALOG.register(
    EventSpec(
        "api.schedule.deferred",
        COMPONENT,
        Level.WARNING,
        "cron occurrence could not be processed",
        {"reason": FieldKind.STRING},
    )
)


class ScheduleSpec(WireRecord):
    version: Literal[1]
    namespace_id: StoredIdentifier
    graph_id: StoredIdentifier
    owner: Identifier
    token_id: Identifier
    team: StrictBool
    schedule: Schedule
    params_json: StrictStr
    request_digest: Sha256

    @property
    def version_id(self) -> str:
        return self.schedule.graph_version.removeprefix(GRAPH_VERSION_PREFIX)

    def next_after(self, now: datetime) -> datetime:
        schedule = self.schedule
        return next_instant(now, schedule.cron, schedule.timezone)

    def request(self) -> PreparedManualStartRequest:
        start = prepare_manual_start_request(
            self.namespace_id,
            self.graph_id,
            json.loads(self.params_json),
            graph_version_id=self.version_id,
        )
        if start.identity.request_digest != self.request_digest:
            raise ValueError("Schedule input identity changed.")
        return start


class Observation(WireRecord):
    version: Literal[1]
    event_id: StoredIdentifier


@dataclass(frozen=True)
class Binding:
    spec: ScheduleSpec
    revision: int
    next_fire: datetime | None
    last: Occurrence | None

    def view(self) -> ScheduleResponse:
        return ScheduleResponse(
            items=(
                ScheduleView(
                    **self.spec.schedule.model_dump(),
                    paused=self.next_fire is None,
                    next_fire_at=self.next_fire,
                    last=self.last,
                ),
            )
        )


async def last_occurrence(
    reader: AsyncConnection, spec: ScheduleSpec, observation: object
) -> Occurrence | None:
    if observation is None:
        return None
    pointer = Observation.model_validate(observation)
    kind, at, run_id, payload = await cron_event(
        reader, spec.namespace_id, pointer.event_id
    )
    payload = parse_json_object(payload)
    if payload.get("binding_id") != spec.graph_id:
        raise ValueError("Invalid schedule event.")
    outcomes = {
        "run.created": "accepted",
        "trigger.skipped": "skipped",
        "trigger.rejected": "rejected",
    }
    return Occurrence.model_validate(
        {
            "scheduled_at": payload.get("scheduled_at"),
            "at": at,
            "graph_version": GRAPH_VERSION_PREFIX + str(payload.get("graph_version")),
            "outcome": outcomes.get(kind),
            "run_id": RUN_PREFIX + run_id if run_id else None,
            "reason": payload.get("reason"),
            "limit": payload.get("limit"),
            "used": payload.get("used"),
        }
    )


def _normalize_legacy_spec(raw: object) -> object:
    document = parse_json_object(raw)
    schedule = document.get("schedule")
    if (
        isinstance(schedule, dict)
        and "cron" not in schedule
        and isinstance(day := schedule.get("day"), str)
        and isinstance(local_time := schedule.get("time"), str)
        and len(local_time) == 5
        and local_time[2] == ":"
        and local_time[:2].isdecimal()
        and local_time[3:].isdecimal()
    ):
        migrated = {k: v for k, v in schedule.items() if k not in ("day", "time")}
        migrated["cron"] = (
            f"{int(local_time[3:])} {int(local_time[:2])} * * {day.upper()}"
        )
        return {**document, "schedule": migrated}
    return document


async def read_binding(
    reader: AsyncConnection, namespace_id: str, graph_id: str, team: bool
) -> Binding | None:
    row = await cron_row(reader, graph_id)
    if row is None:
        return None
    spec = ScheduleSpec.model_validate(_normalize_legacy_spec(row[0]))
    if (spec.namespace_id, spec.graph_id, spec.team) != (namespace_id, graph_id, team):
        raise ValueError("Invalid schedule scope.")
    last = await last_occurrence(reader, spec, row[3])
    expected = None
    if last is not None:
        expected = occurrence_key(
            last.graph_version.removeprefix(GRAPH_VERSION_PREFIX), last.scheduled_at
        )
        if row[2] is not None and row[2] <= last.scheduled_at:
            raise ValueError("Invalid next occurrence.")
    if expected != row[4]:
        raise ValueError("Invalid occurrence cursor.")
    return Binding(spec, row[1], row[2], last)


async def validate_start(
    services: GraphServices,
    clock: Clock,
    principal: Principal,
    request: PreparedManualStartRequest,
    key: str,
    deadline: float,
) -> ManualStartFacts | StartResult:
    return await prepare_start(
        services.start_selection(clock),
        principal,
        request,
        key,
        manual_start_preparation(services, request, key),
        deadline=deadline,
    )


@dataclass(frozen=True)
class ScheduleChange:
    services: GraphServices
    clock: Clock
    principal: Principal
    namespace_id: str
    graph_id: str
    team: bool

    async def apply(
        self,
        writer: AsyncConnection,
        action: Action,
        spec: ScheduleSpec | None,
        facts: ManualStartFacts | None,
    ) -> ScheduleResponse | None:
        ns, graph = self.namespace_id, self.graph_id
        profile = self.services.team_execution
        locks = TransitionLocks(writer)
        await locks.acquire_scopes(
            manual_start_scopes(ns, graph),
            deadline=asyncio.get_running_loop().time() + START_READ_SECONDS,
        )
        if (
            self.team
            and action != "pause"
            and (
                profile is None
                or not await profile.available_for(writer, ns, lock=True)
            )
        ):
            raise GraphAccountRejected()
        operator = await current_operator(
            writer,
            ns,
            self.principal.owner,
            self.principal.token_id,
            self.clock.now,
            team=self.team,
            lock=True,
            managing=True,
        )
        if operator is None:
            raise GraphAccountRejected()
        visible = permits(self.principal, ns, NamespaceOperation.READ) and permits(
            operator, ns, NamespaceOperation.READ
        )
        current = await read_binding(writer, ns, graph, self.team)
        if spec is None:
            if current is None:
                return None
            spec = current.spec
        if facts is not None and not await active_start_version(writer, facts.pin):
            raise GraphAccountRejected()
        if profile is not None and action != "pause":
            await require_profile(writer, profile, ns, graph)
        if (
            current
            and current.spec == spec
            and (action == "set" or (current.next_fire is None) == (action == "pause"))
        ):
            return current.view() if visible else ScheduleResponse(items=())
        now = self.clock.now()
        last = current.last if current is not None else None
        floor = now if last is None else max(now, last.scheduled_at)
        paused = action == "pause" or (
            action == "set" and current is not None and current.next_fire is None
        )
        next_fire = None if paused else spec.next_after(floor)
        revision = 1 if current is None else current.revision + 1
        await save_cron(
            writer, graph, spec.model_dump(mode="json"), revision, now, next_fire
        )
        if not visible:
            return ScheduleResponse(items=())
        return Binding(spec, revision, next_fire, last).view()


class WeeklyRunner:
    def __init__(self, services: GraphServices, clock: Clock) -> None:
        self.services = services
        self.clock = clock
        profile = services.team_execution
        self.sweep = DueCronSweep(profile.namespace_id if profile else None)

    async def tick(self) -> bool:
        try:
            return await self._tick()
        except (
            CronChanged,
            DatabaseSnapshotRejected,
            GraphAccountRejected,
            SQLAlchemyError,
            ScopeDeadlineExpired,
            StartReadFailed,
            TimedScopeLockFailed,
            ValueError,
            RecursionError,
            OverflowError,
        ) as error:
            diagnostics = current_diagnostics()
            if diagnostics is not None:
                diagnostics.logger(COMPONENT).emit(
                    DEFERRED, reason=type(error).__name__
                )
            return False

    async def _tick(self) -> bool:
        services, clock = self.services, self.clock
        database, profile = services.database, services.team_execution
        deadline = asyncio.get_running_loop().time() + START_READ_SECONDS
        async with database.read_snapshot(deadline=deadline) as reader:
            due = await self.sweep.next_due(reader, clock.now())
            if due is None or due.binding_id != due.graph_id:
                return False
            binding = await read_binding(
                reader, due.namespace_id, due.graph_id, profile is not None
            )
            if (
                binding is None
                or binding.next_fire != due.fire_at
                or binding.revision != due.revision
            ):
                return False
            spec = binding.spec
            operator = await current_operator(
                reader,
                due.namespace_id,
                spec.owner,
                spec.token_id,
                clock.now,
                team=spec.team,
                lock=False,
            )
        request = await asyncio.to_thread(spec.request)
        expires_at = None
        if spec.schedule.misfire == "skip":
            grace = timedelta(seconds=spec.schedule.misfire_grace_seconds)
            expires_at = min(due.fire_at + grace, spec.next_after(due.fire_at))
        occurrence = CronOccurrence(
            due,
            request,
            spec.version_id,
            spec.owner,
            spec.token_id,
            profile,
            services.identifiers,
            clock.now,
            spec.next_after,
            expires_at,
        )
        facts = None
        if operator is not None and not occurrence.expired(clock.now()):
            result = await validate_start(
                services, clock, operator, request, due.key(spec.version_id), deadline
            )
            if (
                result is None
                or result is StartRefusal.PARAMETERS_UNAVAILABLE
                or isinstance(result, StartAcceptance)
                and result.outcome
                in (AcceptanceOutcome.READ_EXPIRED, AcceptanceOutcome.SELECTION_BUSY)
            ):
                return False
            if isinstance(result, ManualStartFacts):
                facts = result

        async def write(writer: AsyncConnection) -> bool:
            return await occurrence.settle(
                writer,
                facts,
                authorized=operator is not None,
                deadline=deadline,
            )

        return await database.run(write)
