import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from hashlib import sha256

from fastapi import FastAPI
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request
from starlette.responses import Response

from kora.api.authentication import authenticate_route
from kora.api.console_routes import ConsoleRoutes
from kora.api.errors import deployment_validation_error
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.improvement_evidence import record_remark
from kora.api.improvement_routes import graph_draft, guard_review, propose
from kora.api.responses import error_response
from kora.api.review_checks import check, evidence_digest, fixture
from kora.api.review_history import events, history, unpack
from kora.api.review_judge import RUBRIC, Provider, judge, judge_timeout
from kora.api.review_matrix import Prepared, prepare, recordings, report, trials
from kora.api.routes import RouteName
from kora.api.run_event_route import (
    READ_BUDGET,
    authorized_run,
    bounded_run_read,
    refusal,
)
from kora.api.run_result_route import (
    ResultIdentityMismatch,
    ResultTooLarge,
    RunResultRoute,
    RunResultUnavailable,
)
from kora.db import run_reviews as store
from kora.db.connection import DatabaseSnapshotRejected, DatabaseWriterRejected
from kora.db.maintenance import NativeReadUnavailable
from kora.db.retention import RetentionSnapshotError
from kora.engine.approval_cost_totals import ApprovalCostOverflow
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.eval_benchmark import Trial, compare
from kora.ir.diagnostic_collection import DiagnosticCollection
from kora.models.errors import ApiErrorCode as Code
from kora.models.errors import ApiErrorEnvelope
from kora.models.improvement import GraphDraft, Propose, Remark
from kora.models.launchable_graphs import GraphName
from kora.models.run_result import RunResult
from kora.models.run_review import (
    HISTORY_BYTES,
    REVIEW_BYTES,
    Assess,
    Assessment,
    BenchmarkReport,
    Decide,
    Draft,
    Handoff,
    Matrix,
    ReviewCommand,
    ReviewEntry,
    ReviewInputError,
    ReviewReceipt,
    RunReview,
    Stop,
    review_size_error,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import Authenticator, Principal
from kora.protocols.eval_cases import CaseDraft, RunConditions
from kora.protocols.time import Clock

FINISHED = CATALOG.register(
    EventSpec(
        "api.run_review.finished",
        COMPONENT,
        Level.DEBUG,
        "run review finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)


def _invalid_review(error: ReviewInputError) -> Response:
    return error_response(
        deployment_validation_error(
            DiagnosticCollection((error.finding,), (), 0, 0),
            request_id=current_exchange().request_id,
        ),
        method="POST",
    )


class SessionRefused(Exception):
    def __init__(self, response: Response) -> None:
        self.response = response


class Refused(Exception):
    def __init__(self, code: Code = Code.CONFLICT) -> None:
        self.code = code


def _encode(entry: ReviewEntry) -> str:
    document = entry.model_dump_json()
    if len(document.encode()) > REVIEW_BYTES:
        raise Refused()
    return document


@dataclass(frozen=True)
class Access:
    routes: "ReviewRoutes"
    request: Request
    principal: Principal
    namespace: str
    selected: store.ReviewSource
    deadline: float

    @property
    def now(self) -> datetime:
        return self.routes.clock.now()

    @property
    def transcripts(self) -> bool:
        return permits(self.principal, self.namespace, NamespaceOperation.RESULT)

    @property
    def operator(self) -> bool:
        return permits(self.principal, self.namespace, NamespaceOperation.START)

    async def current(self) -> None:
        routes = self.routes
        if current_exchange().route == RouteName.CONSOLE_REVIEW_RUN:
            if routes.console is None:
                raise Refused(Code.UNAUTHENTICATED)
            rejected = await routes.console.authorize_read(self.request)
            if rejected is not None:
                raise SessionRefused(rejected)
            authority = current_exchange().principal
        else:
            authority = await authenticate_route(
                self.request,
                routes.authenticator,
                routes.clock,
                "user",
                current_authority=True,
            )
        if isinstance(authority, ApiErrorEnvelope):
            raise Refused(authority.error.code)
        if authority != self.principal:
            raise Refused(Code.FORBIDDEN)
        if self.request.method == "POST" and not self.selected.eligible(self.now):
            raise Refused(Code.NOT_FOUND)

    async def read_result(self, item: store.ReviewSource) -> RunResult | None:
        if not item.eligible(self.now):
            raise Refused(Code.NOT_FOUND)
        if item.status != "succeeded":
            return None
        result = await self.routes.results.verified(
            self.namespace, item.id, version_id="gv_" + item.graph.version_id
        )
        return result[0] if result else None


@dataclass(frozen=True)
class Action:
    access: Access
    command: ReviewCommand
    digest: str
    entry: ReviewEntry

    def include(self, items: tuple[store.ReviewSource, ...]) -> "Action":
        end = min((item.expires_at for item in items if item.expires_at), default=None)
        return replace(
            self,
            entry=ReviewEntry.model_validate(
                {
                    **self.entry.model_dump(),
                    "expires_at": end,
                    "sources": tuple("run_" + item.id for item in items),
                }
            ),
        )

    async def store_entry(
        self, entry: ReviewEntry, *, previous: ReviewEntry | None = None
    ) -> None:
        access = self.access
        await access.current()
        async with access.routes.results.database.transaction(
            admission_deadline=access.deadline
        ) as writer:
            if entry.expires_at and entry.expires_at <= access.now:
                raise Refused(Code.NOT_FOUND)
            if previous is None:
                await guard_review(
                    writer, access.namespace, access.selected, access.now, entry
                )
                await store.reserve(
                    writer,
                    access.selected.id,
                    entry.key,
                    self.digest,
                    entry.at,
                    entry.expires_at,
                    _encode(entry),
                )
            elif not await store.replace_entry(
                writer,
                access.selected.id,
                entry.key,
                _encode(previous),
                _encode(entry),
                access.now,
            ):
                raise Refused()

    async def assess(self, operation: Assess) -> ReviewEntry:
        access = self.access
        selected = access.selected
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            sample = await fixture(reader, access.namespace, selected)
            journal, partial_page = await events(reader, access.namespace, selected.id)
        result = await access.read_result(selected)
        checked = check(
            sample, operation.expected, result, failed=selected.status == "failed"
        )
        event_id = next(
            (
                row.id
                for row in journal
                if result
                and row.kind == "attempt.succeeded"
                and row.attempt_id == result.attempt_id
                and row.node_path == result.node_path
            ),
            None,
        )
        assessment = Assessment(
            task_id=operation.task_id,
            checker=sample.checker,
            check=checked.check,
            reason=checked.reason,
            step=result.node_path if result else "run",
            attempt_id=result.attempt_id if result else None,
            evidence=evidence_digest(sample, result, operation.expected),
            judge="unavailable" if operation.judge else "not_selected",
            rubric=RUBRIC.version,
            needs_human_review=operation.judge or checked.check != "pass",
        )
        initial = ReviewEntry.model_validate(
            {**self.entry.model_dump(), "assessment": assessment}
        )
        await self.store_entry(initial)
        if not operation.judge:
            return initial
        if access.routes.judge_slot.locked():
            return initial
        async with access.routes.judge_slot:
            await access.current()
            verdict = await judge(
                access.routes.provider,
                access.principal,
                access.namespace,
                sample,
                result,
                None if partial_page else event_id,
                checked,
                assessment,
            )
        final = ReviewEntry.model_validate(
            {**self.entry.model_dump(), "assessment": verdict}
        )
        await self.store_entry(final, previous=initial)
        return final

    async def benchmark(
        self,
        operation: Matrix | Handoff | GraphDraft,
        prepared: Prepared,
        *,
        target_reason: str | None = None,
    ) -> tuple[ReviewEntry, tuple[Trial, ...]]:
        access = self.access
        preview = prepared.preview
        current = ReviewEntry.model_validate(
            {
                **self.entry.model_dump(),
                "comparison": BenchmarkReport.model_validate(
                    {**preview.model_dump(), "state": "running", "reason": "partial"}
                ),
            }
        )
        if isinstance(operation, Matrix):
            if operation.action == "preview":
                return ReviewEntry.model_validate(
                    {**self.entry.model_dump(), "comparison": preview}
                ), ()
            if operation.plan_digest != preview.plan_digest or (
                preview.budget in ("unknown", "over")
                and not operation.accept_unknown_or_over
            ):
                raise Refused()
            await self.store_entry(current)
        rows: tuple[Trial, ...] = ()
        for pair in operation.cases:
            for repeat, recording in enumerate(recordings(pair), start=1):
                await access.current()
                before = prepared.inputs[recording.baseline_run_id]
                after = prepared.inputs[recording.candidate_run_id]
                expected = pair.example.expected
                answers = (
                    check(before.sample, expected, None, plain=True),
                    check(
                        before.sample,
                        expected,
                        await access.read_result(before.source),
                        failed=before.source.status == "failed",
                    ),
                    check(
                        after.sample,
                        expected,
                        await access.read_result(after.source),
                        failed=after.source.status == "failed",
                    ),
                )
                if (
                    target_reason
                    and pair == operation.cases[0]
                    and (
                        answers[1].check != "fail" or answers[1].reason != target_reason
                    )
                ):
                    raise Refused()
                rows += trials(prepared, pair, repeat, answers)
                updated = ReviewEntry.model_validate(
                    {**current.model_dump(), "comparison": report(prepared, rows)}
                )
                if isinstance(operation, Matrix):
                    await self.store_entry(updated, previous=current)
                current = updated
        return current, rows

    async def decision(
        self, operation: Decide | Handoff | Propose | GraphDraft
    ) -> ReviewEntry:
        access = self.access
        handoff = None
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            _, groups = await history(
                reader,
                access.namespace,
                access.selected,
                access.now,
                transcripts=True,
                operator=True,
                judge_enabled=False,
            )
            group = groups.get(operation.cause_id)
            if group is None or self.entry.run_id not in group.view.runs:
                raise Refused()
            items = [
                await store.source(reader, access.namespace, run[4:])
                for run in group.view.runs
            ]
            if isinstance(operation, Decide):
                entry = ReviewEntry.model_validate(
                    {
                        **self.include(tuple(items)).entry.model_dump(),
                        "cause_id": operation.cause_id,
                        "reason": operation.reason,
                    }
                )
            else:
                prepared = await prepare(
                    reader,
                    access.namespace,
                    access.selected,
                    operation.cases,
                    operation.soft_usd,
                    access.now,
                )
                items.extend(record.source for record in prepared.inputs.values())
                base = self.include(tuple(dict.fromkeys(items))).entry
                if isinstance(operation, Propose):
                    proposal, _ = await propose(
                        reader, access.namespace, group, prepared, operation
                    )
                    entry = ReviewEntry.model_validate(
                        {
                            **base.model_dump(),
                            "cause_id": operation.cause_id,
                            "reason": proposal.edit.rule,
                            "proposal": proposal,
                        }
                    )
                else:
                    saved = await store.entries(
                        reader,
                        access.selected.id,
                        access.now,
                        key=operation.benchmark_key,
                    )
                    benchmark = unpack(saved[0], access.selected) if saved else None
                    if (
                        not benchmark
                        or benchmark.action != "benchmark"
                        or not benchmark.comparison
                        or benchmark.comparison.state != "finished"
                        or benchmark.comparison.plan_digest
                        != prepared.preview.plan_digest
                    ):
                        raise Refused()
                    draft = None
                    if isinstance(operation, GraphDraft):
                        draft, evidence = await graph_draft(
                            reader,
                            access.namespace,
                            access.selected,
                            access.now,
                            group,
                            prepared,
                            operation,
                            base.actor_digest,
                            benchmark.at,
                        )
                    else:
                        plan = prepared.plan
                        evidence = group.review.for_graph_change(
                            plan.cases[0], plan.cases[1:], plan.checker_sha256
                        )
                    entry = ReviewEntry.model_validate(
                        {
                            **base.model_dump(),
                            "cause_id": operation.cause_id,
                            "reason": evidence.change,
                            "benchmark_key": benchmark.key,
                            "graph_draft": draft,
                        }
                    )
                    handoff = (prepared, benchmark.comparison, evidence)
        if handoff is not None and isinstance(operation, (Handoff, GraphDraft)):
            replay, original, proof = handoff
            checked, rows = await self.benchmark(
                operation, replay, target_reason=proof.observations[0].reason
            )
            if checked.comparison != original or not proof.ready_for_review(
                compare(replay.plan, rows), "candidate"
            ):
                raise Refused()
        await self.store_entry(entry)
        return entry

    async def stop(self, operation: Stop) -> ReviewEntry:
        access = self.access
        await access.current()
        async with access.routes.results.database.transaction(
            admission_deadline=access.deadline
        ) as writer:
            saved = await store.entries(
                writer, access.selected.id, access.now, key=operation.benchmark_key
            )
            if not saved:
                raise Refused(Code.NOT_FOUND)
            previous = unpack(saved[0], access.selected)
            comparison = previous.comparison
            if (
                previous.action != "benchmark"
                or not comparison
                or comparison.state != "running"
            ):
                raise Refused()
            cancelled = BenchmarkReport.model_validate(
                {
                    **comparison.model_dump(),
                    "state": "cancelled",
                    "recommendation": None,
                    "reason": "stopped",
                }
            )
            if not await store.replace_entry(
                writer,
                access.selected.id,
                previous.key,
                saved[0].document,
                _encode(
                    ReviewEntry.model_validate(
                        {**previous.model_dump(), "comparison": cancelled}
                    )
                ),
                access.now,
            ):
                raise Refused()
            entry = ReviewEntry.model_validate(
                {
                    **self.entry.model_dump(),
                    "benchmark_key": previous.key,
                    "sources": previous.sources,
                    "expires_at": previous.expires_at,
                    "comparison": cancelled,
                }
            )
            await store.reserve(
                writer,
                access.selected.id,
                entry.key,
                self.digest,
                access.now,
                entry.expires_at,
                _encode(entry),
            )
        return entry

    async def execute(self) -> ReviewReceipt:
        access = self.access
        selected = access.selected
        operation = self.command.operation
        if isinstance(operation, GraphDraft) and not permits(
            access.principal, access.namespace, NamespaceOperation.APPROVE
        ):
            raise Refused(Code.FORBIDDEN)
        prepared = None
        remark = None
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            saved = await store.entries(
                reader, selected.id, access.now, key=self.command.key
            )
            if saved:
                if saved[0].digest != self.digest:
                    raise Refused(Code.IDEMPOTENCY_MISMATCH)
                return ReviewReceipt(
                    run_id=self.entry.run_id,
                    key=self.entry.key,
                    entry=unpack(saved[0], selected),
                )
            if isinstance(operation, Remark):
                journal, partial_page = await events(
                    reader, access.namespace, selected.id
                )
                if partial_page:
                    raise Refused()
                remark = record_remark(self.entry, operation, journal)
            if isinstance(operation, Draft):
                sample = await fixture(reader, access.namespace, selected)
                draft = CaseDraft(
                    case_id=operation.case_id,
                    task_class=sample.task,
                    task_id=operation.task_id,
                    run_id=self.entry.run_id,
                    version_id=self.entry.version_id,
                    source=operation.source,
                    conditions=RunConditions(
                        revision=operation.revision,
                        fixture_sha256=sample.digest,
                        environment_sha256=selected.contract_digest,
                    ),
                    reproducible=False,
                )
                return ReviewReceipt(
                    run_id=self.entry.run_id, key=self.entry.key, draft=draft
                )
            if isinstance(operation, Matrix):
                prepared = await prepare(
                    reader,
                    access.namespace,
                    selected,
                    operation.cases,
                    operation.soft_usd,
                    access.now,
                )
        if isinstance(operation, Remark):
            if remark is None:
                raise Refused()
            await self.store_entry(remark)
            result = remark
        elif isinstance(operation, Assess):
            result = await self.assess(operation)
        elif isinstance(operation, Stop):
            result = await self.stop(operation)
        elif isinstance(operation, Matrix):
            if prepared is None:
                raise Refused()
            result, _ = await self.include(
                tuple(row.source for row in prepared.inputs.values())
            ).benchmark(operation, prepared)
        else:
            result = await self.decision(operation)
        return ReviewReceipt(run_id=self.entry.run_id, key=self.entry.key, entry=result)


@dataclass(frozen=True)
class ReviewRoutes:
    results: RunResultRoute
    authenticator: Authenticator
    clock: Clock
    console: ConsoleRoutes | None
    provider: Provider | None
    judge_slot: asyncio.Lock = field(default_factory=asyncio.Lock)

    def register(self, app: FastAPI) -> None:
        for method, model, operation in (
            ("GET", RunReview, "get_run_review"),
            ("POST", ReviewReceipt, "review_run"),
        ):
            app.add_api_route(
                RouteName.RUN_REVIEW.value,
                self.endpoint,
                methods=[method],
                operation_id=operation,
                response_model=model,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 422, 500, 503)
                },
                openapi_extra={
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ReviewCommand"}
                            }
                        },
                    }
                }
                if method == "POST"
                else None,
            )
        if self.console:
            app.add_api_route(
                RouteName.CONSOLE_REVIEW_RUN.value,
                self.endpoint,
                methods=["GET", "POST"],
                include_in_schema=False,
            )

    async def endpoint(self, ns: GraphName, run: str, request: Request) -> Response:
        if current_exchange().route == RouteName.CONSOLE_REVIEW_RUN:
            if not self.console:
                return refusal(Code.NOT_FOUND)
            session = await self.console.operation_session(request)
            if isinstance(session, Response):
                return session
        if request.scope.get("query_string") or (
            request.method == "POST"
            and request.headers.getlist("content-type") != ["application/json"]
        ):
            return refusal(Code.VALIDATION)
        data = bytearray()
        return await bounded_run_read(
            request,
            FINISHED,
            partial(self.handle, ns, run, request, data),
            timeout_seconds=judge_timeout(self.provider) + 2
            if request.method == "POST"
            else 5,
            max_body=REVIEW_BYTES if request.method == "POST" else 0,
            capture=data,
            oversized=(lambda: _invalid_review(review_size_error()))
            if request.method == "POST"
            else None,
        )

    async def handle(
        self,
        ns: str,
        run: str,
        request: Request,
        data: bytearray,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        scoped.set()
        try:
            async with asyncio.timeout_at(deadline):
                if not await body:
                    if request.method == "POST":
                        return _invalid_review(review_size_error()), 0
                    return refusal(Code.VALIDATION), 0
                content: bytes | None = None
                deadline_at = None
                principal = current_exchange().principal
                if principal is None:
                    raise Refused(Code.UNAUTHENTICATED)
                async with self.results.database.read_snapshot(
                    deadline=deadline
                ) as reader:
                    target = await authorized_run(
                        reader, ns, run, NamespaceOperation.READ, denied=Code.NOT_FOUND
                    )
                    if isinstance(target, Response):
                        return target, 0
                    selected = await store.source(reader, *target)
                    access = Access(
                        self, request, principal, target[0], selected, deadline
                    )
                    if request.method == "GET":
                        view, _ = await history(
                            reader,
                            target[0],
                            selected,
                            access.now,
                            transcripts=access.transcripts,
                            operator=access.operator,
                            judge_enabled=self.provider is not None,
                        )
                        deadline_at = view.evidence_expires_at
                        content = view.model_dump_json().encode()
                    elif not access.operator or not access.transcripts:
                        raise Refused(Code.FORBIDDEN)
                    elif not selected.eligible(access.now):
                        raise Refused(Code.NOT_FOUND)
                await access.current()
                if request.method == "POST":
                    command = ReviewCommand.decode(data)
                    actor = sha256(principal.owner.encode()).hexdigest()
                    digest = sha256(
                        actor.encode() + command.model_dump_json().encode()
                    ).hexdigest()
                    entry = ReviewEntry(
                        key=command.key,
                        run_id=run,
                        version_id="gv_" + selected.graph.version_id,
                        action=command.operation.action,
                        at=access.now,
                        actor_digest=actor,
                        expires_at=selected.expires_at,
                        sources=(run,),
                    )
                    receipt = await Action(access, command, digest, entry).execute()
                    await access.current()
                    if (
                        receipt.entry
                        and receipt.entry.expires_at
                        and receipt.entry.expires_at <= access.now
                    ):
                        raise Refused(Code.NOT_FOUND)
                    content = receipt.model_dump_json().encode()
                if deadline_at is not None and deadline_at <= access.now:
                    raise Refused(Code.NOT_FOUND)
                if content is None or len(content) > HISTORY_BYTES:
                    raise Refused()
                return Response(content, media_type="application/json"), 1
        except ReviewInputError as error:
            return _invalid_review(error), 0
        except SessionRefused as error:
            return error.response, 0
        except Refused as error:
            return refusal(error.code), 0
        except (TimeoutError, ResultTooLarge, ApprovalCostOverflow):
            return refusal(Code.CONFLICT, READ_BUDGET), 0
        except (
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            NativeReadUnavailable,
            RunResultUnavailable,
            RetentionSnapshotError,
        ):
            return refusal(Code.UNAVAILABLE), 0
        except (ResultIdentityMismatch, IntegrityError):
            return refusal(Code.CONFLICT), 0
        except ValueError:
            return refusal(Code.VALIDATION), 0
