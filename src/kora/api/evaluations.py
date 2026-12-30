import asyncio
import re
from collections.abc import Awaitable
from dataclasses import dataclass, replace

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.candidates import Access, SessionExpired
from kora.api.errors import (
    DependencyRetryContext,
    definitive_error,
    dependency_unavailable,
)
from kora.api.evaluation_plan import (
    Conflict,
    Environment,
    independent,
    named,
    target,
)
from kora.api.evaluation_report import compare
from kora.api.evaluation_runner import EvaluationRunner
from kora.api.exchange import current_exchange
from kora.api.experiment_report import release_gate
from kora.api.graph_deployment_route import BodyRejected, read_bytes, read_json_body
from kora.api.graph_protection import WorkingVersionMissing
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.db import evaluations as storage
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import DatabaseSnapshotRejected, DatabaseWriterRejected
from kora.db.graph_defaults import select_protected_version
from kora.db.graph_value_json import GraphValueRejected
from kora.db.namespace_reads import granted_namespace_id
from kora.db.protection import GraphProtected, Protection, lock_protection_graph
from kora.db.team_admin_queries import insert_team_audit_event
from kora.db.team_authentication import CandidateAccess, TeamAuthorityInvalid
from kora.db.team_authorization_schema import (
    evaluations_available,
    experiments_available,
    protection_available,
)
from kora.db.transactions import writer_transaction
from kora.engine.authorization import NamespaceOperation, authorized_namespace_ids
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_replay import StartReadFailed
from kora.models.errors import ApiError, ApiErrorEnvelope, EmptyDetails, WireRecord
from kora.models.errors import ApiErrorCode as Code
from kora.models.evaluations import (
    COMMAND_BYTES,
    EVALUATION_BYTES,
    Action,
    EvaluationCommand,
    EvaluationPlan,
    EvaluationReceipt,
    EvaluationReport,
    Evaluations,
    EvaluationSummary,
    Rollback,
    fingerprint,
)
from kora.models.run_events import ULID_PATTERN
from kora.protocols.identity import instant_wire


class StaleStart(Conflict):
    pass


async def release_history(
    connection: AsyncConnection, plan: EvaluationPlan
) -> tuple[EvaluationReceipt, ...]:
    records = await storage.Store(connection, plan.graph_id).receipts(plan.id[3:])
    return tuple(EvaluationReceipt.model_validate_json(item) for item in records)


@dataclass(frozen=True, slots=True)
class EvaluationRoutes:
    runner: EvaluationRunner

    @property
    def env(self) -> Environment:
        return self.runner.env

    async def rollback(
        self,
        connection: AsyncConnection,
        record: Protection,
        authority: CandidateAccess,
    ) -> Rollback | None:
        identity = record.baseline_id
        store = storage.Store(connection, record.graph_id)
        row = await store.release(identity)
        if row is None:
            return None
        receipt = EvaluationReceipt.model_validate_json(row)
        job, plan = await self.env.plan(connection, identity)
        if (
            job.state != "released"
            or receipt.plan_digest != job.digest
            or receipt.revision != record.revision
            or receipt.selected != plan.trial.version
            or receipt.baseline != plan.baseline.version
            or record.baseline_digest != plan.trial.deployment_digest
        ):
            return None
        usable = await store.version(plan.baseline.version[3:], "active")
        return Rollback(
            plan_id=plan.id,
            plan_digest=job.digest,
            previous_version=plan.baseline.version,
            previous_number=plan.baseline.number,
            can_rollback=usable is not None
            and usable.deployment_digest == plan.baseline.deployment_digest
            and named(self.env.settings, authority),
        )

    async def report(
        self,
        connection: AsyncConnection,
        record: Protection,
        identity: str,
        owner: str,
        authority: CandidateAccess,
        *,
        lock: bool,
    ) -> EvaluationReport:
        report = await self.paired(
            connection, record, identity, owner, authority, lock=lock
        )
        if report.state != "finished":
            return report
        digest, blocker, decision = await release_gate(
            connection,
            self.env,
            self.runner.read,
            report.plan,
            report.report_digest,
            lock=lock,
        )
        fields: dict[str, object] = report.model_dump(
            round_trip=True, exclude_unset=True
        )
        fields["report_digest"] = digest
        if blocker:
            fields["eligible"] = False
            fields["blockers"] = (*report.blockers, blocker)
            fields["actions"] = tuple(
                action
                for action in report.actions
                if action != "release"
                and not (
                    action == "reject" and blocker in ("experiment_pending", "critical")
                )
            )
        else:
            fields["experiment_decision"] = decision
        return EvaluationReport.model_validate(fields)

    async def paired(
        self,
        connection: AsyncConnection,
        record: Protection,
        identity: str,
        owner: str,
        authority: CandidateAccess,
        *,
        lock: bool,
    ) -> EvaluationReport:
        env = self.env
        job, plan = await self.env.plan(connection, identity)
        now = env.routes.clock.now()
        if now >= plan.expires_at:
            raise Conflict()
        history = await release_history(connection, plan)
        reviewer = job.reviewer_id
        valid = True
        try:
            await env.require(connection, record, plan, reviewer, lock=lock)
        except (Conflict, GraphAccountRejected, GraphValueRejected):
            valid = False
        state = job.state
        if state != "proposed" and not any(
            item.action == "confirm"
            and item.actor_id == reviewer
            and item.plan_digest == job.digest
            for item in history
        ):
            valid = False
        busy = await storage.Store(connection, record.graph_id).active_plan()
        pairs, scores, blockers, digest = await compare(
            connection, self.runner.read, plan, job, now, active=busy == identity
        )
        if not valid and "stale" not in blockers:
            blockers.append("stale")
        if state == "finished" and (
            not reviewer
            or job.started_at is None
            or job.finished_at is None
            or not any(
                item.action == "start"
                and item.plan_digest == job.digest
                and item.actor_id == job.operator_id
                and item.at == job.started_at
                for item in history
            )
        ):
            valid = False
            blockers.append("unverified")
        maker = (
            named(env.settings, authority)
            and independent(plan, owner)
            and authority.transcripts
        )
        actions: list[Action] = []
        if valid and maker and state == "proposed":
            actions.append("confirm")
        if valid and authority.operator and state == "confirmed" and busy is None:
            actions.append("start")
        if authority.operator and state == "running" and busy == identity:
            actions.append("stop")
        if valid and maker and state == "finished":
            actions.append("reject")
            if not blockers and busy is None:
                actions.append("release")
        return EvaluationReport(
            plan=plan,
            reviewer_id=reviewer,
            operator_id=job.operator_id,
            started_at=job.started_at,
            finished_at=job.finished_at,
            stop_reason=job.stop_reason,
            state=state,
            pairs=tuple(pairs),
            scores=scores,
            blockers=tuple(blockers),
            eligible=not blockers,
            report_digest=digest,
            actions=tuple(actions),
            history=history,
        )

    async def status(self, access: Access, identity: str | None) -> Evaluations:
        env = self.env
        settings = env.settings
        db = env.services.database
        async with db.read_snapshot() as reader:
            authority = await access.current(
                reader, settings.namespace_id, env.routes.clock, lock=False
            )
            if not authority.viewer or (
                identity is not None and not authority.transcripts
            ):
                raise TeamAuthorityInvalid()
            record = await env.current(reader)
            graph = record.graph_id
            store = storage.Store(reader, graph)
            version = await store.version(record.baseline_id, "active")
            if version is None:
                raise Conflict()
            selected = version.number
            rows = await store.plans()
            available = env.team.confirmed() and await env.team.available_for(
                reader, settings.namespace_id, lock=False
            )
            can_propose = available and authority.editor and authority.transcripts
            busy = await store.active_plan() if authority.operator else None
            starts: frozenset[str] = frozenset()
            confirmed = tuple(
                row.id
                for row in rows
                if row.state == "confirmed" and row.revision == record.revision
            )
            can_start = (
                authority.operator and available and busy is None and bool(confirmed)
            )
            if can_start or can_propose:
                try:
                    revision = await GraphAccounts().require_for_skip(
                        reader, settings.namespace_id, graph, lock=False
                    )
                except GraphAccountRejected:
                    can_propose = False
                else:
                    if can_start:
                        starts = await store.startable(
                            confirmed, instant_wire(env.routes.clock.now()), revision
                        )
            if can_propose and not any(row.revision == record.revision for row in rows):
                try:
                    baseline, _ = await target(
                        reader,
                        env,
                        GraphResourceScope(
                            settings.namespace_id, graph, record.baseline_id
                        ),
                        "active",
                    )
                except Conflict:
                    can_propose = False
                else:
                    can_propose = baseline.deployment_digest == record.baseline_digest
            items = tuple(
                EvaluationSummary(
                    plan_id="ev_" + row.id,
                    number=row.number,
                    revision=row.revision,
                    candidate_id="rc_" + row.candidate_id,
                    state=row.state,
                    plan_digest=row.digest,
                    operator_action="start"
                    if row.id in starts
                    else "stop"
                    if row.state == "running" and row.id == busy
                    else None,
                )
                for row in rows
            )
            report = (
                await self.report(
                    reader,
                    record,
                    identity,
                    access.principal.owner,
                    authority,
                    lock=False,
                )
                if identity
                else None
            )
            rollback = await self.rollback(reader, record, authority)
        async with db.read_transaction() as reader:
            fresh = await access.current(
                reader, settings.namespace_id, env.routes.clock, lock=False
            )
            if fresh != authority:
                raise TeamAuthorityInvalid()
            if await env.current(reader) != record:
                raise Conflict()
        access.check()
        if report is not None and env.routes.clock.now() >= report.plan.expires_at:
            raise Conflict()
        return Evaluations(
            revision=record.revision,
            selected="gv_" + record.baseline_id,
            selected_number=selected,
            can_read=authority.transcripts,
            can_propose=can_propose,
            available=available,
            rollback=rollback,
            items=items,
            report=report,
        )

    async def mutate(
        self, access: Access, command: EvaluationCommand
    ) -> EvaluationReceipt:
        env = self.env
        settings = env.settings
        namespace, graph = settings.namespace_id, settings.graph_id
        actor = access.principal
        decision = None
        action = command.action
        async with env.services.database.transaction() as writer:
            locks = TransitionLocks(writer)
            await locks.acquire_scopes(
                manual_start_scopes(namespace, graph),
                deadline=asyncio.get_running_loop().time() + START_READ_SECONDS,
            )
            if (
                await lock_protection_graph(writer, namespace, graph) != env.graph_name
                or not await writer.run_sync(evaluations_available)
                or not await writer.run_sync(experiments_available)
                or not await writer.run_sync(protection_available)
            ):
                raise Conflict()
            authority = await access.current(
                writer, namespace, env.routes.clock, lock=True
            )
            if action in ("start", "stop"):
                allowed = authority.operator
            elif action == "propose":
                allowed = (
                    authority.editor and authority.viewer and authority.transcripts
                )
            else:
                allowed = named(settings, authority) and (
                    action == "rollback" or authority.transcripts
                )
            if not allowed:
                raise TeamAuthorityInvalid()
            record = await env.current(writer)
            store = storage.Store(writer, graph)
            prior = await store.action(command.key)
            if prior is not None:
                if prior.actor_id != actor.owner or prior.request_digest != fingerprint(
                    command
                ):
                    raise Conflict()
                receipt = EvaluationReceipt.model_validate_json(prior.receipt)
                if (
                    receipt.action != action
                    or receipt.actor_id != actor.owner
                    or receipt.plan_id != "ev_" + prior.plan_id
                ):
                    raise Conflict()
                return receipt
            if record.revision != command.expected_revision:
                raise Conflict()
            now = env.routes.clock.now()
            if action == "propose":
                plan = await env.prepare(writer, command, actor, record, now)
            else:
                if not command.plan_id:
                    raise Conflict()
                identity = command.plan_id[3:]
                job, plan = await env.plan(writer, identity)
                if job.digest != command.plan_digest:
                    raise Conflict()
                if action in ("confirm", "reject", "release") and not independent(
                    plan, actor.owner
                ):
                    raise TeamAuthorityInvalid()
                if action == "rollback":
                    rollback = await self.rollback(writer, record, authority)
                    if (
                        rollback is None
                        or not rollback.can_rollback
                        or rollback.plan_id != plan.id
                        or rollback.previous_version != command.previous_version
                    ):
                        raise Conflict()
                    expected = plan.baseline
                    checked, _ = await target(
                        writer,
                        env,
                        GraphResourceScope(namespace, graph, expected.version[3:]),
                        "active",
                    )
                    if checked != expected:
                        raise Conflict()
                    await GraphAccounts().require_for_skip(
                        writer, namespace, graph, lock=True
                    )
                elif action == "stop":
                    if job.state != "running" or await store.active_plan() != identity:
                        raise Conflict()
                else:
                    report = await self.report(
                        writer, record, identity, actor.owner, authority, lock=True
                    )
                    if action == "start" and "stale" in report.blockers:
                        raise StaleStart()
                    decision = report.experiment_decision
                    if action == "release" and (
                        (command.acknowledge_uncertainty is True)
                        != (report.experiment_decision == "descriptive_uncertainty")
                    ):
                        raise Conflict()
                    if action not in report.actions or (
                        action in ("release", "reject")
                        and report.report_digest != command.report_digest
                    ):
                        raise Conflict()

                    def current() -> None:
                        if (
                            not env.team.confirmed()
                            or env.routes.clock.now() >= plan.expires_at
                        ):
                            raise Conflict()

                    writer_transaction(writer).before_commit(current)
                if action == "confirm":
                    await store.transition(identity, "confirmed", reviewer=actor.owner)
                elif action == "start":
                    await store.transition(
                        identity,
                        "running",
                        at=now,
                        operator=actor.owner,
                        credential=actor.token_id,
                    )
                elif action == "stop":
                    await store.transition(identity, "stopping", stop="cancelled")
                elif action == "reject":
                    await store.transition(identity, "rejected")
                else:
                    releasing = action == "release"
                    selected = plan.trial if releasing else plan.baseline
                    await store.transition(
                        identity, "released" if releasing else "rolled_back", at=now
                    )
                    updated = replace(
                        record,
                        revision=record.revision + 1,
                        baseline_id=selected.version[3:],
                        baseline_digest=selected.deployment_digest,
                        prompt_digest=selected.prompt_digest,
                    )
                    await select_protected_version(writer, record, updated, now)
                    record = updated

            receipt = EvaluationReceipt(
                experiment_decision=decision if action == "release" else None,
                action=action,
                plan_id=plan.id,
                plan_digest=fingerprint(plan),
                report_digest=command.report_digest,
                actor_id=actor.owner,
                at=now,
                revision=record.revision,
                baseline=plan.baseline.version,
                trial=plan.trial.version,
                selected="gv_" + record.baseline_id,
                reason=command.reason,
            )
            await store.record(
                command.key,
                storage.SavedAction(
                    plan.id[3:],
                    actor.owner,
                    action,
                    fingerprint(command),
                    receipt.model_dump_json(),
                ),
            )
            await insert_team_audit_event(
                writer,
                env.services.identifiers,
                namespace,
                "graph.evaluation_" + action,
                {"kind": "user", "owner": actor.owner, "token_id": actor.token_id},
                {
                    "graph_id": graph,
                    "plan_id": plan.id,
                    "plan_digest": receipt.plan_digest,
                    "receipt_digest": fingerprint(receipt),
                    "revision": record.revision,
                    "selected": receipt.selected,
                    "environment": receipt.environment,
                },
                now,
            )
            return receipt

    async def authorize(
        self, request: Request, ns: str, graph: str
    ) -> Access | Response | Code:
        active = None
        browser = False
        if current_exchange().route in (
            RouteName.CONSOLE_EVALUATIONS,
            RouteName.CONSOLE_EXPERIMENTS,
        ):
            session = await self.env.routes.console.operation_session(request)
            if isinstance(session, Response):
                return session
            active, browser = session
        principal = current_exchange().principal
        if principal is None or not principal.team_grants:
            return Code.FORBIDDEN
        access = Access(principal, active, browser)
        grants = authorized_namespace_ids(
            principal, NamespaceOperation.READ
        ) + authorized_namespace_ids(principal, NamespaceOperation.START)
        async with self.env.services.database.read_transaction() as reader:
            if (
                await granted_namespace_id(reader, ns, grants)
                != self.env.settings.namespace_id
            ):
                return Code.FORBIDDEN
        if graph != self.env.graph_name or ns != self.env.ns:
            return Code.NOT_FOUND
        return access

    async def handle(
        self, request: Request, ns: str, graph: str
    ) -> Response | Evaluations | EvaluationReceipt | Code:
        access = await self.authorize(request, ns, graph)
        if not isinstance(access, Access):
            return access
        query = request.scope.get("query_string", b"")
        if request.method == "POST":
            if query or request.headers.getlist("content-type") != ["application/json"]:
                return Code.VALIDATION
            body = await read_json_body(request, EvaluationCommand, COMMAND_BYTES)
            return await self.mutate(access, body)
        await read_bytes(request, 0)
        if query and not re.fullmatch(f"plan=ev_{ULID_PATTERN}".encode(), query):
            return Code.VALIDATION
        return await self.status(access, query[8:].decode("ascii") if query else None)

    async def endpoint(self, request: Request, ns: str, graph: str) -> Response:
        return await recorded_response(request, self.handle(request, ns, graph))

    def register(self, app: FastAPI) -> None:
        schema = EvaluationCommand.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        schema.pop("$defs")
        for method, model, operation in (
            ("GET", Evaluations, "evaluations"),
            ("POST", EvaluationReceipt, "evaluation_action"),
        ):
            app.add_api_route(
                RouteName.EVALUATIONS.value,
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
                            "name": "plan",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "pattern": f"^ev_{ULID_PATTERN}$",
                            },
                        }
                    ]
                },
            )
        app.add_api_route(
            RouteName.CONSOLE_EVALUATIONS.value,
            self.endpoint,
            methods=["GET", "POST"],
            include_in_schema=False,
        )


async def recorded_response(
    request: Request,
    operation: Awaitable[Response | WireRecord | Code],
) -> Response:
    identifier = current_exchange().request_id
    try:
        async with asyncio.timeout(15):
            result = await operation
        if isinstance(result, Response):
            return result
        if isinstance(result, Code):
            envelope = definitive_error(result, request_id=identifier)
        else:
            body = result.model_dump_json().encode()
            if len(body) > EVALUATION_BYTES:
                raise Conflict()
            return Response(
                body,
                media_type="application/json",
            )
    except BodyRejected as error:
        envelope = error.envelope(identifier)
    except SessionExpired:
        envelope = definitive_error(Code.UNAUTHENTICATED, request_id=identifier)
    except TeamAuthorityInvalid:
        envelope = definitive_error(Code.FORBIDDEN, request_id=identifier)
    except StaleStart:
        envelope = ApiErrorEnvelope(
            error=ApiError(
                code=Code.CONFLICT,
                message=(
                    "This plan is stale. Refresh the evaluation listing and ask "
                    "the graph owner to check the worker and graph account. "
                    "If the account changed, request a new plan and confirmation."
                ),
                retryable=False,
                details=EmptyDetails(),
                request_id=identifier,
            )
        )
    except (
        Conflict,
        GraphProtected,
        GraphAccountRejected,
        WorkingVersionMissing,
        GraphValueRejected,
        ValidationError,
        ValueError,
    ):
        envelope = definitive_error(Code.CONFLICT, request_id=identifier)
    except (
        DatabaseSnapshotRejected,
        DatabaseWriterRejected,
        SQLAlchemyError,
        ClaimSourcesRejected,
        LockError,
        StartReadFailed,
        TimeoutError,
    ):
        envelope = dependency_unavailable(
            DependencyRetryContext.READ
            if request.method == "GET"
            else DependencyRetryContext.UNKNOWN_OUTCOME,
            request_id=identifier,
        )
    return error_response(envelope, method=request.method)
