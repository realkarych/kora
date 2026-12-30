import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, TypedDict

from fastapi import FastAPI
from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.candidates import Access
from kora.api.evaluation_plan import Conflict, classifier, named
from kora.api.evaluations import EvaluationRoutes, recorded_response
from kora.api.experiment_report import (
    binding,
    compute,
    critical,
    digest,
    exact_classifier,
    observation,
    qualifications,
    qualified,
    receipt,
    records,
    retire_previous,
    source_for,
    version,
)
from kora.api.experiment_runner import ExperimentRunner, check_time, coverage
from kora.api.graph_deployment_route import read_bytes, read_json_body
from kora.api.routes import RouteName
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.db.experiments import Saved, SeriesRow, Store
from kora.db.protection import lock_protection_graph
from kora.db.team_admin_queries import insert_team_audit_event
from kora.db.team_authentication import (
    CandidateAccess,
    TeamAuthorityInvalid,
    TeamDirectory,
)
from kora.db.team_authorization_schema import (
    evaluations_available,
    experiments_available,
    protection_available,
)
from kora.engine.locks import TransitionLocks
from kora.engine.start_capacity import manual_start_scopes
from kora.models.errors import ApiErrorCode as Code
from kora.models.errors import ApiErrorEnvelope, WireRecord
from kora.models.evaluations import COMMAND_BYTES, fingerprint
from kora.models.experiments import (
    MAX_ACTIONS,
    MAX_TOGGLES,
    Action,
    BlindItem,
    BlindQueue,
    ExperimentCommand,
    ExperimentReceipt,
    ExperimentReport,
    ExperimentView,
    LabelReceipt,
    Series,
)

INSTRUCTIONS = (
    "Use the first message only. Choose billing for payment issues including "
    "duplicate charges, delivery for delays including paid orders, and other "
    "for everything else."
)
REVIEW_INSTRUCTIONS = (
    "Use the first message only. Choose the outcome that best fits the message."
)


class ReceiptContext(TypedDict):
    action: Action
    plan_id: str
    digest: str
    actor_id: str


def public(saved: ExperimentReceipt) -> ExperimentReceipt | LabelReceipt:
    if saved.action == "label":
        if not saved.item or not saved.revision:
            raise Conflict()
        return LabelReceipt(item=saved.item, revision=saved.revision, at=saved.at)
    return saved


def controls(
    row: SeriesRow,
    series: Series,
    now: datetime,
    authority: CandidateAccess,
    *,
    maker: bool,
    toggles: int,
) -> list[Action]:
    if row.sequence >= MAX_ACTIONS:
        return []
    actions: list[Action] = []
    if (
        row.report is None
        and now < series.intake_until
        and row.state in ("open", "paused")
    ):
        if maker or authority.operator:
            actions.append("stop")
            if toggles < MAX_TOGGLES:
                actions.append("pause" if row.state == "open" else "resume")
        if authority.operator and row.state == "open":
            actions.append("deliver")
    if maker and not row.report and now >= series.cutoff:
        actions.append("finalize")
    return actions


@dataclass(frozen=True, slots=True)
class ExperimentRoutes:
    evaluations: EvaluationRoutes

    @property
    def runner(self) -> ExperimentRunner:
        return ExperimentRunner(self.evaluations)

    def recorded_panels(
        self, namespace_id: str, graph_id: str, name: str, ir: str
    ) -> Literal["evaluations", "experiments"] | None:
        env = self.evaluations.env
        if (
            namespace_id != env.settings.namespace_id
            or graph_id != env.settings.graph_id
            or name != env.graph_name
        ):
            return None
        contract = classifier(ir, env.ns, name, checked=False)
        if contract is not None and contract.experiments:
            return "experiments"
        return "evaluations"

    async def reviewer(
        self, connection: AsyncConnection, access: Access, series: Series, *, lock: bool
    ) -> None:
        env = self.runner.env
        actor = access.principal
        if (
            actor.owner != series.reviewer_id
            or await TeamDirectory().reviewer_expiry(
                connection,
                actor.owner,
                env.settings.namespace_id,
                None if access.browser else actor.token_id,
                lock=lock,
            )
            is None
        ):
            raise TeamAuthorityInvalid()

    async def status(
        self, access: Access, *, labels: bool
    ) -> ExperimentView | BlindQueue:
        env = self.runner.env
        graph, ns = env.settings.graph_id, env.settings.namespace_id
        db = env.services.database
        actor = access.principal.owner
        async with db.read_snapshot() as reader:
            authority = await access.current(reader, ns, env.routes.clock, lock=False)
            if not authority.viewer and not authority.operator:
                raise TeamAuthorityInvalid()
            record = await env.current(reader)
            store = Store(reader, graph)
            row = await store.series()
            if row is None:
                if labels:
                    raise TeamAuthorityInvalid()
                return ExperimentView()
            series = binding(row)
            if labels:
                await self.reviewer(reader, access, series, lock=False)
            now = env.routes.clock.now()
            if now >= series.expires_at or record.revision > series.selection_revision:
                if labels or not await retire_previous(store, row, env, commit=False):
                    raise Conflict()
                return ExperimentView()
            if not labels and actor == series.reviewer_id:
                raise TeamAuthorityInvalid()
            series, plan = await self.runner.verify(store, row, lock=False)
            data = await records(store, row, series)
            items: list[BlindItem] = []
            result: ExperimentView | BlindQueue
            if labels:
                for ticket in data.tickets:
                    end = ticket.assigned_at + timedelta(days=1)
                    label = data.labels.get(ticket.id)
                    revision = label.revision if label else 0
                    if (
                        row.sequence < MAX_ACTIONS
                        and now < end
                        and revision is not None
                        and revision < 3
                    ):
                        items.append(
                            BlindItem(
                                item=ticket.id,
                                source=await source_for(reader, plan, series, ticket),
                                revision=revision,
                                deadline=end,
                            )
                        )
                result = BlindQueue(
                    items=tuple(items),
                    instructions=INSTRUCTIONS
                    if series.outcomes is MISSING
                    else REVIEW_INSTRUCTIONS,
                    outcomes=series.outcomes,
                )
            else:
                view = authority.viewer and authority.transcripts
                maker = view and actor == series.maker_id
                report = None
                if view and row.report:
                    report = await compute(
                        store, self.evaluations.runner.read, plan, row, series, data
                    )
                    if (
                        report != ExperimentReport.model_validate_json(row.report)
                        or fingerprint(report) != row.report_digest
                    ):
                        raise Conflict()
                result = ExperimentView(
                    plan_id=series.plan_id,
                    digest=row.digest,
                    series=series if view else None,
                    state=row.state,
                    assigned=row.assigned,
                    planned=len(series.sources),
                    actions=tuple(
                        controls(
                            row,
                            series,
                            now,
                            authority,
                            maker=maker,
                            toggles=data.toggles,
                        )
                    ),
                    report=report,
                    history=data.history if report and maker else None,
                )
        async with db.read_transaction() as reader:
            if (
                await access.current(reader, ns, env.routes.clock, lock=False)
                != authority
            ):
                raise TeamAuthorityInvalid()
            if labels:
                await self.reviewer(reader, access, series, lock=False)
            await qualified(reader, env, plan, series, lock=False)
            if (
                await Store(reader, graph).series() != row
                or (await env.current(reader)).revision != series.selection_revision
            ):
                raise Conflict()
        access.check()
        if env.routes.clock.now() >= series.expires_at or any(
            item.deadline <= env.routes.clock.now() for item in items
        ):
            raise Conflict()
        return result

    async def create(
        self,
        store: Store,
        previous: SeriesRow | None,
        access: Access,
        authority: CandidateAccess,
        command: ExperimentCommand,
    ) -> SeriesRow:
        env = self.runner.env
        actor = access.principal.owner
        if (
            not command.cohort
            or not command.minutes
            or not command.hypothesis
            or not command.role
            or not command.reviewer_id
            or not command.plan_id
        ):
            raise Conflict()
        if not named(env.settings, authority) or not authority.transcripts:
            raise TeamAuthorityInvalid()
        writer = store.connection
        record = await env.current(writer)
        report = await self.evaluations.paired(
            writer, record, command.plan_id[3:], actor, authority, lock=True
        )
        plan = report.plan
        if (
            not exact_classifier(plan)
            or not report.eligible
            or "release" not in report.actions
            or fingerprint(plan) != command.digest
            or report.report_digest != command.report_digest
        ):
            raise Conflict()
        if previous and not await retire_previous(store, previous, env, commit=True):
            raise Conflict()
        if await store.series(prompt=plan.trial.prompt_digest):
            raise Conflict()
        await coverage(env, writer, plan, command.cohort)
        now = env.routes.clock.now()
        end = now + timedelta(minutes=command.minutes)
        cutoff = end + timedelta(days=1)
        if cutoff >= plan.expires_at:
            raise Conflict()
        grants = await qualifications(
            writer, plan, actor, command.reviewer_id, lock=True
        )
        if grants is None:
            raise Conflict()
        series = Series(
            plan_id=plan.id,
            plan_digest=fingerprint(plan),
            report_digest=report.report_digest,
            maker_id=actor,
            qualification_digest=grants,
            reviewer_id=command.reviewer_id,
            baseline=plan.baseline,
            trial=plan.trial,
            selection_revision=plan.revision,
            account_revision=plan.account_revision,
            profile_digest=plan.profile_digest,
            role=command.role,
            hypothesis=command.hypothesis,
            sources=tuple(fingerprint(source) for source in command.cohort),
            opened_at=now,
            intake_until=end,
            cutoff=cutoff,
            expires_at=plan.expires_at,
            outcomes=plan.outcomes,
            critical="billing_as_other" if plan.critical is MISSING else plan.critical,
        )
        await qualified(writer, env, plan, series, lock=True)
        check_time(env, writer, end)
        row = SeriesRow(
            plan.id[3:],
            record.graph_id,
            previous.number + 1 if previous else 1,
            plan.trial.prompt_digest,
            fingerprint(series),
            series.model_dump_json(),
            "open",
            0,
            1,
            None,
            None,
        )
        await store.create(row)
        return row

    async def mutate(
        self, access: Access, command: ExperimentCommand
    ) -> ExperimentReceipt | LabelReceipt | Code:
        env = self.runner.env
        graph, ns = env.settings.graph_id, env.settings.namespace_id
        actor, action = access.principal, command.action
        ids = env.services.identifiers
        async with env.services.database.transaction() as writer:
            run_id = ids.new()
            locks = TransitionLocks(writer)
            if action == "deliver":
                await locks.acquire_run(run_id)
            await locks.acquire_scopes(
                manual_start_scopes(ns, graph),
                deadline=asyncio.get_running_loop().time() + START_READ_SECONDS,
            )
            if (
                await lock_protection_graph(writer, ns, graph) != env.graph_name
                or not await writer.run_sync(experiments_available)
                or not await writer.run_sync(evaluations_available)
                or not await writer.run_sync(protection_available)
            ):
                raise Conflict()
            authority = await access.current(writer, ns, env.routes.clock, lock=True)
            store = Store(writer, graph)
            latest = await store.series()
            prior = await store.lookup(digest(command.key))
            if prior and (
                prior.actor_id != actor.owner
                or prior.request_digest != fingerprint(command)
            ):
                raise Conflict()
            if action == "authorize" and not prior:
                row = await self.create(store, latest, access, authority, command)
                series = binding(row)
                saved = ExperimentReceipt(
                    action=action,
                    plan_id=series.plan_id,
                    digest=row.digest,
                    actor_id=actor.owner,
                    at=series.opened_at,
                )
            else:
                row = await store.series(identity=prior.series_id) if prior else latest
                if row is None:
                    raise Conflict()
                series = binding(row)
                maker = (
                    series.maker_id == actor.owner
                    and named(env.settings, authority)
                    and authority.transcripts
                )
                if action == "label":
                    await self.reviewer(writer, access, series, lock=True)
                elif (
                    actor.owner == series.reviewer_id
                    or (action == "deliver" and not authority.operator)
                    or (action in ("authorize", "finalize") and not maker)
                    or (not maker and not authority.operator)
                ):
                    raise TeamAuthorityInvalid()
                elif command.plan_id != series.plan_id or command.digest != (
                    series.plan_digest if action == "authorize" else row.digest
                ):
                    raise Conflict()
                series, plan = await self.runner.verify(store, row, lock=True)
                check_time(env, writer, series.expires_at)
                data = await records(store, row, series)
                if prior:
                    saved = receipt(prior, row)
                    if saved.action == "deliver":
                        original = next(
                            (item for item in data.tickets if item.id == saved.item),
                            None,
                        )
                        if (
                            not original
                            or await source_for(writer, plan, series, original)
                            != command.source
                        ):
                            raise Conflict()
                    return public(saved)
                now = env.routes.clock.now()
                if row.report or row.sequence >= MAX_ACTIONS:
                    raise Conflict()
                if action != "label" and action not in controls(
                    row, series, now, authority, maker=maker, toggles=data.toggles
                ):
                    raise Conflict()
                context = ReceiptContext(
                    action=action,
                    plan_id=series.plan_id,
                    digest=row.digest,
                    actor_id=actor.owner,
                )
                if action in ("deliver", "resume"):
                    for previous in data.tickets:
                        if previous.evidence is None and previous != data.tickets[-1]:
                            raise Conflict()
                        if previous.evidence is not None:
                            await observation(
                                store,
                                self.evaluations.runner.read,
                                plan,
                                series,
                                previous,
                                now,
                                [],
                            )
                    row = await self.runner.settle(
                        store, row, series, plan, resume=action == "resume"
                    )
                    if row.state in ("critical", "limit", "stale"):
                        await store.update(row)
                        return Code.CONFLICT
                if action == "deliver":
                    if (
                        row.assigned
                        and (await store.tickets(row.id))[-1].evidence is None
                    ):
                        raise Conflict()
                    ticket = await self.runner.deliver(
                        store, locks, actor, row, series, plan, command, run_id
                    )
                    saved = ExperimentReceipt(
                        **context,
                        at=ticket.assigned_at,
                        item=ticket.id,
                        arm=ticket.arm,
                        source_digest=ticket.source_digest,
                        ticket_digest=ticket.ticket_digest,
                        run_id="run_" + run_id,
                        version=version(series, ticket).version,
                    )
                    row = replace(
                        row,
                        assigned=row.assigned + 1,
                        state="full"
                        if row.assigned + 1 == len(series.sources)
                        else "open",
                    )
                elif action == "label":
                    item = next((t for t in data.tickets if t.id == command.item), None)
                    if (
                        not item
                        or command.revision is None
                        or command.label is None
                        or command.label.topic not in series.topics
                    ):
                        raise Conflict()
                    before = data.labels.get(item.id)
                    if (
                        command.revision != (before.revision if before else 0)
                        or now < item.assigned_at
                    ):
                        raise Conflict()
                    check_time(env, writer, item.assigned_at + timedelta(days=1))
                    saved = ExperimentReceipt(
                        **context,
                        at=now,
                        item=item.id,
                        source_digest=item.source_digest,
                        label=command.label,
                        revision=command.revision + 1,
                    )
                    result = await observation(
                        store, self.evaluations.runner.read, plan, series, item, now, []
                    )
                    if critical(result, item, (*data.history, saved), series):
                        row = replace(row, state="critical")
                elif action == "finalize":
                    row = await self.runner.settle(store, row, series, plan)
                    data = await records(store, row, series)
                    if data.tickets and data.tickets[-1].evidence is None:
                        raise Conflict()
                    report = await compute(
                        store, self.evaluations.runner.read, plan, row, series, data
                    )
                    saved = ExperimentReceipt(
                        **context, at=now, report_digest=fingerprint(report)
                    )
                    row = replace(
                        row,
                        report=report.model_dump_json(),
                        report_digest=saved.report_digest,
                        state="closed" if row.state in ("open", "full") else row.state,
                    )
                else:
                    check_time(env, writer, series.intake_until)
                    saved = ExperimentReceipt(**context, at=now)
                    row = replace(
                        row,
                        state="paused"
                        if action == "pause"
                        else "open"
                        if action == "resume"
                        else "stopped",
                    )
                row = replace(row, sequence=row.sequence + 1)
                await store.update(row)
            await store.record(
                Saved(
                    digest(command.key),
                    row.id,
                    row.sequence,
                    actor.owner,
                    action,
                    fingerprint(command),
                    saved.model_dump_json(),
                    fingerprint(saved),
                )
            )
            await insert_team_audit_event(
                writer,
                ids,
                ns,
                "graph.experiment_" + action,
                {"kind": "user", "owner": actor.owner, "token_id": actor.token_id},
                {
                    "graph_id": graph,
                    "series_digest": row.digest,
                    "state": row.state,
                    "receipt_digest": fingerprint(saved),
                },
                saved.at,
            )
            return public(saved)

    async def handle(
        self, request: Request, ns: str, graph: str
    ) -> Response | Code | WireRecord:
        access = await self.evaluations.authorize(request, ns, graph)
        if not isinstance(access, Access):
            return access
        query = request.scope.get("query_string", b"")
        if request.method == "POST":
            if query or request.headers.getlist("content-type") != ["application/json"]:
                return Code.VALIDATION
            return await self.mutate(
                access, await read_json_body(request, ExperimentCommand, COMMAND_BYTES)
            )
        await read_bytes(request, 0)
        if query not in (b"", b"queue=labels"):
            return Code.VALIDATION
        return await self.status(access, labels=bool(query))

    async def endpoint(self, request: Request, ns: str, graph: str) -> Response:
        return await recorded_response(request, self.handle(request, ns, graph))

    def register(self, app: FastAPI) -> None:
        schema = ExperimentCommand.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        schema.pop("$defs")
        for method, model, operation in (
            ("GET", ExperimentView | BlindQueue, "experiments"),
            ("POST", ExperimentReceipt | LabelReceipt, "experiment_action"),
        ):
            app.add_api_route(
                RouteName.EXPERIMENTS.value,
                self.endpoint,
                methods=[method],
                operation_id=operation,
                response_model=model,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 422, 503)
                },
                openapi_extra={
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": schema}},
                    }
                }
                if method == "POST"
                else {
                    "parameters": [
                        {
                            "name": "queue",
                            "in": "query",
                            "schema": {"type": "string", "enum": ["labels"]},
                        }
                    ]
                },
            )
        app.add_api_route(
            RouteName.CONSOLE_EXPERIMENTS.value,
            self.endpoint,
            methods=["GET", "POST"],
            include_in_schema=False,
        )
