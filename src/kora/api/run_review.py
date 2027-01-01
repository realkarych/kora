import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from hashlib import sha256
from secrets import token_bytes

import httpx
from fastapi import FastAPI
from pydantic import MISSING
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.authentication import authenticate_route
from kora.api.benchmark_provider import BenchmarkProvider
from kora.api.benchmark_report import matrix_report
from kora.api.console_routes import ConsoleRoutes
from kora.api.errors import deployment_validation_error
from kora.api.exchange import COMPONENT, current_exchange
from kora.api.improvement_evidence import record_remark
from kora.api.improvement_routes import (
    ImprovementVerification,
    assessed_targets,
    graph_draft,
    guard_review,
    proposal_request,
    propose,
)
from kora.api.judge_actions import JudgeReview
from kora.api.judge_settings import SettingsConflict, configure, preference
from kora.api.judge_step import judge_step
from kora.api.judge_worker import JudgeInstallation
from kora.api.live_benchmark import Observation, PreparedMatrix, observe, prepare_matrix
from kora.api.responses import error_response
from kora.api.review_checks import (
    Fixture,
    check,
    evidence_digest,
    fixture,
    verify_example,
)
from kora.api.review_contract import contract, review_source
from kora.api.review_history import events, history, unpack
from kora.api.review_judge import (
    PERSONAL_POST_SECONDS,
    RUBRIC,
    PersonalProvider,
    Provider,
    judge,
)
from kora.api.review_matrix import (
    LEGACY_RECORDED_ATTEMPTS,
    Prepared,
    RunId,
    prepare,
    recordings,
    report,
    trials,
)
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
from kora.db.connection import (
    WRITER_ENTRY_NATIVE_ERRORS,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.maintenance import NativeReadUnavailable
from kora.db.retention import RetentionSnapshotError
from kora.db.run_event_reads import run_event_scope
from kora.engine.approval_cost_totals import ApprovalCostOverflow
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.eval_benchmark import Trial, compare
from kora.ir.diagnostic_collection import DiagnosticCollection
from kora.ir.review import ReviewRule
from kora.models.errors import ApiErrorCode as Code
from kora.models.errors import ApiErrorEnvelope
from kora.models.improvement import GraphDraft, Propose, Remark
from kora.models.judge import (
    ConfigureJudge,
    JudgeCalibrate,
    JudgePreflight,
    JudgeReport,
    JudgeRun,
)
from kora.models.launchable_graphs import GraphName
from kora.models.live_benchmark import MatrixReport, MatrixRequest, State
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


def _cancel_comparison(report: BenchmarkReport, reason: str) -> BenchmarkReport:
    return BenchmarkReport.model_validate(
        {
            **report.model_dump(),
            "state": "cancelled",
            "recommendation": None,
            "reason": reason,
        }
    )


def _command_digest(actor: str, command: ReviewCommand) -> str:
    body = command.model_dump_json().encode()
    if isinstance(command.operation, Assess) and command.operation.judge is False:
        body = b"assess.opt-out.v1\0" + body
    return sha256(actor.encode() + body).hexdigest()


def _legacy_command_digest(actor: str, command: ReviewCommand) -> str | None:
    operation = command.operation
    if (
        isinstance(operation, Assess)
        and operation.judge is not True
        and operation.judge_revision is MISSING
    ):
        previous = Assess.model_validate({**operation.model_dump(), "judge": False})
    elif (
        isinstance(operation, MatrixRequest)
        and operation.action == "matrix_run"
        and operation.mode == "recorded"
        and "max_attempts" not in operation.limits.model_fields_set
    ):
        limits = {
            **operation.limits.model_dump(),
            "max_attempts": LEGACY_RECORDED_ATTEMPTS,
        }
        previous = MatrixRequest.model_validate(
            {**operation.model_dump(), "limits": limits}
        )
    else:
        return None
    body = ReviewCommand(key=command.key, operation=previous).model_dump_json()
    return sha256(actor.encode() + body.encode()).hexdigest()


@dataclass(frozen=True)
class Access:
    routes: "ReviewRoutes"
    request: Request
    principal: Principal
    namespace: str
    selected: store.ReviewSource
    timer: asyncio.Timeout

    @property
    def deadline(self) -> float:
        deadline = self.timer.when()
        if deadline is None:
            raise RuntimeError("missing review deadline")
        return deadline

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

    async def read_result(
        self, item: store.ReviewSource, sample: Fixture
    ) -> RunResult | None:
        if not item.eligible(self.now):
            raise Refused(Code.NOT_FOUND)
        if item.status != "succeeded":
            return None
        result = await self.routes.results.verified(
            self.namespace,
            item.id,
            version_id="gv_" + item.graph.version_id,
            step=sample.review.step if sample.review else None,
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
        self,
        entry: ReviewEntry,
        *,
        previous: ReviewEntry | None = None,
        verification: ImprovementVerification | None = None,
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
                    writer,
                    access.namespace,
                    access.selected,
                    access.now,
                    entry,
                    verification,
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
                store.judge_key(entry.judgment.delivery_id)
                if entry.judgment
                else entry.key,
                _encode(previous),
                _encode(entry),
                access.now,
            ):
                raise Refused()

    async def store_failure(self, entry: ReviewEntry, *, previous: ReviewEntry) -> None:
        now = asyncio.get_running_loop().time()
        deadline = min(now + 0.5, self.access.deadline - 0.25)
        if deadline <= now:
            return
        try:
            async with asyncio.timeout_at(deadline) as timer:
                recovery = replace(self, access=replace(self.access, timer=timer))
                await recovery.store_entry(entry, previous=previous)
        except Refused as error:
            if error.code != Code.CONFLICT:
                raise
        except (
            TimeoutError,
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            *WRITER_ENTRY_NATIVE_ERRORS,
        ):
            return

    async def assess(self, operation: Assess) -> ReviewEntry:
        access = self.access
        selected = access.selected
        entry = self.entry
        source = selected
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            sample = await fixture(reader, access.namespace, selected)
            settings = (
                (await preference(reader, access, sample.review)).settings
                if sample.review and operation.judge is not False
                else None
            )
            if operation.judge_revision is not MISSING and (
                not settings or operation.judge_revision != settings.revision
            ):
                raise SettingsConflict
            if operation.example:
                example = operation.example
                original = sample
                if example.run_id != self.entry.run_id:
                    identity = RunId.validate_python(example.run_id)[4:]
                    if not await run_event_scope(reader, access.namespace, identity):
                        raise Refused(Code.NOT_FOUND)
                    source = await review_source(reader, access.namespace, identity)
                    if not source.eligible(access.now):
                        raise Refused(Code.NOT_FOUND)
                    original = await fixture(reader, access.namespace, source)
                    if sample != original or (
                        (selected.legacy_encoding or source.legacy_encoding)
                        and selected.graph.graph_id != source.graph.graph_id
                    ):
                        raise ValueError("mismatched inputs or checker")
                    entry = self.include((selected, source)).entry
                verify_example(source, original, example)
            journal, partial_page = await events(reader, access.namespace, selected.id)
        result = await access.read_result(selected, sample)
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
        enabled = bool(settings and settings.enabled)
        requested = enabled or operation.judge is True
        assessment = Assessment(
            task_id=operation.task_id,
            checker=sample.checker,
            check=checked.check,
            reason=checked.reason,
            step=result.node_path if result else "run",
            attempt_id=result.attempt_id if result else None,
            evidence=evidence_digest(sample, result, operation.expected),
            judge="unavailable" if requested else "not_selected",
            rubric="step_review.v1"
            if enabled
            else sample.review.kind
            if sample.review
            else RUBRIC.version,
            judge_revision=settings.revision
            if settings and settings.enabled
            else MISSING,
            needs_human_review=requested or checked.check != "pass",
        )
        initial = ReviewEntry.model_validate(
            {**entry.model_dump(), "assessment": assessment}
        )
        await self.store_entry(initial)
        if not requested:
            return initial
        if access.routes.judge_slot.locked():
            return initial
        async with access.routes.judge_slot:
            await access.current()
            verdict = (
                await judge_step(
                    replace(self, entry=initial),
                    source,
                    settings,
                    operation,
                    assessment,
                )
                if settings and settings.enabled
                else await judge(
                    access.routes.provider,
                    access.principal,
                    access.namespace,
                    sample,
                    result,
                    None if partial_page else event_id,
                    checked,
                    assessment,
                    access.timer,
                )
            )
        final = ReviewEntry.model_validate(
            {**entry.model_dump(), "assessment": verdict}
        )
        await self.store_entry(final, previous=initial)
        return final

    async def _legacy_benchmark(
        self, reader: AsyncConnection, operation: Matrix, prepared: Prepared
    ) -> Prepared:
        legacy = prepared.legacy_approval(operation.soft_usd)
        if legacy is None or legacy.preview.plan_digest != operation.plan_digest:
            raise Refused()
        access = self.access
        for saved in await store.entries(reader, access.selected.id, access.now):
            entry = unpack(saved, access.selected)
            proposal = entry.proposal
            if (
                entry.action != "propose"
                or not proposal
                or proposal.plan_digest != operation.plan_digest
                or entry.actor_digest != self.entry.actor_digest
                or entry.at > self.entry.at
                or entry.cause_id != proposal.cause_id
            ):
                continue
            request = proposal_request(proposal, operation)
            command = ReviewCommand(key=entry.key, operation=request)
            if saved.digest != _command_digest(self.entry.actor_digest, command):
                raise Refused()
            _, groups = await history(
                reader,
                access.namespace,
                access.selected,
                access.now,
                transcripts=access.transcripts,
                operator=access.operator,
                judge_enabled=False,
            )
            group = groups.get(proposal.cause_id)
            if not group or group.review.status != "confirmed":
                raise Refused()
            if set(entry.sources) != set(group.sources).union(legacy.inputs):
                raise Refused()
            current, _ = await propose(reader, access.namespace, group, legacy, request)
            if current != proposal:
                raise Refused()
            return legacy
        raise Refused()

    async def benchmark(
        self,
        operation: Matrix | Handoff | GraphDraft,
        prepared: Prepared,
        *,
        target_reason: str | None = None,
    ) -> tuple[ReviewEntry, tuple[Trial, ...], ImprovementVerification | None]:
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
                return (
                    ReviewEntry.model_validate(
                        {**self.entry.model_dump(), "comparison": preview}
                    ),
                    (),
                    None,
                )
            if operation.plan_digest != preview.plan_digest or (
                preview.budget in ("unknown", "over")
                and not operation.accept_unknown_or_over
            ):
                raise Refused()
            await self.store_entry(current)
        rows: tuple[Trial, ...] = ()
        verification = ImprovementVerification(prepared) if target_reason else None
        for pair in operation.cases:
            for repeat, recording in enumerate(recordings(pair), start=1):
                await access.current()
                before = prepared.inputs[recording.baseline_run_id]
                after = prepared.inputs[recording.candidate_run_id]
                expected = pair.example.expected
                try:
                    baseline = await access.read_result(before.source, before.sample)
                    candidate = await access.read_result(after.source, after.sample)
                except RunResultUnavailable:
                    if isinstance(operation, Matrix) and current.comparison:
                        comparison = _cancel_comparison(
                            current.comparison, "result_unavailable"
                        )
                        failed = ReviewEntry.model_validate(
                            {**current.model_dump(), "comparison": comparison}
                        )
                        await self.store_failure(failed, previous=current)
                    raise
                if verification and pair == operation.cases[0]:
                    verification.observe(recording.baseline_run_id, baseline)
                    verification.observe(recording.candidate_run_id, candidate)
                answers = (
                    check(before.sample, expected, None, plain=True),
                    check(
                        before.sample,
                        expected,
                        baseline,
                        failed=before.source.status == "failed",
                    ),
                    check(
                        after.sample,
                        expected,
                        candidate,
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
        return current, rows, verification

    async def decision(
        self, operation: Decide | Handoff | Propose | GraphDraft
    ) -> ReviewEntry:
        access = self.access
        handoff = None
        assessed: tuple[str, ...] = ()
        verification = None
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            view, groups = await history(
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
                await review_source(reader, access.namespace, run[4:])
                for run in group.sources
            ]
            if any(not item.eligible(access.now) for item in items):
                raise Refused(Code.NOT_FOUND)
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
                    verification = ImprovementVerification(prepared)
                    assessed = await assessed_targets(
                        reader, prepared, group, view.sample, access.now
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
                    ):
                        raise Refused()
                    digest = benchmark.comparison.plan_digest
                    if digest != prepared.preview.plan_digest:
                        prepared = prepared.legacy_approval(operation.soft_usd)
                    if prepared is None or digest != prepared.preview.plan_digest:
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
        if verification:
            for name in assessed:
                record = verification.prepared.inputs[name]
                result = await access.read_result(record.source, record.sample)
                verification.observe(name, result)
        if handoff is not None and isinstance(operation, (Handoff, GraphDraft)):
            replay, original, proof = handoff
            checked, rows, verification = await self.benchmark(
                operation, replay, target_reason=proof.observations[0].reason
            )
            if checked.comparison != original or not proof.ready_for_review(
                compare(replay.plan, rows), "candidate"
            ):
                raise Refused()
        await self.store_entry(entry, verification=verification)
        return entry

    async def matrix(
        self, request: MatrixRequest, prepared: PreparedMatrix
    ) -> ReviewEntry:
        preview = prepared.preview
        access = self.access
        routes = access.routes
        if request.action == "matrix_preview":
            return ReviewEntry.model_validate(
                {**self.entry.model_dump(), "matrix": preview}
            )
        if (
            request.plan_digest != preview.plan_digest
            or any(c.issue for c in preview.preflight)
            or preview.mode == "live"
            and not request.authorize_spend
            or preview.budget in ("unknown", "over")
            and not request.accept_unknown_or_over
            or routes.matrix_slot.locked()
        ):
            raise Refused()
        observations: list[Observation] = []

        def checkpoint(state: State) -> ReviewEntry:
            return ReviewEntry.model_validate(
                {
                    **self.entry.model_dump(),
                    "matrix": matrix_report(prepared, observations, state),
                }
            )

        async with routes.matrix_slot:
            current = checkpoint("running")
            await self.store_entry(current)
            width = request.limits.max_parallel
            deadline = min(
                access.deadline - 0.5,
                asyncio.get_running_loop().time() + request.limits.timeout_seconds,
            )
            settled: list[Observation | BaseException] = []
            try:
                for offset in range(0, len(prepared.cells), width):
                    async with asyncio.timeout_at(deadline):
                        await access.current()
                        if current.expires_at and current.expires_at <= access.now:
                            raise Refused(Code.NOT_FOUND)
                        async with routes.results.database.read_snapshot(
                            deadline=deadline
                        ) as reader:
                            saved = await store.entries(
                                reader, access.selected.id, access.now, key=current.key
                            )
                            if not saved or saved[0].document != _encode(current):
                                raise Refused()
                        tasks = [
                            asyncio.create_task(
                                observe(
                                    prepared,
                                    cell,
                                    routes.benchmark_provider,
                                    access.read_result,
                                )
                            )
                            for cell in prepared.cells[offset : offset + width]
                        ]
                    identity = (access.selected.id, current.key)
                    routes.inflight[identity] = tasks
                    try:
                        async with asyncio.timeout_at(deadline):
                            for done in asyncio.as_completed(tasks):
                                observations.append(await done)
                                updated = checkpoint(
                                    "finished"
                                    if len(observations) == len(prepared.cells)
                                    else "running"
                                )
                                await self.store_entry(updated, previous=current)
                                current = updated
                    except asyncio.CancelledError:
                        if identity not in routes.inflight:
                            raise Refused() from None
                        raise
                    finally:
                        routes.inflight.pop(identity, None)
                        for task in tasks:
                            task.cancel()
                        settled = await asyncio.gather(*tasks, return_exceptions=True)
                return current
            except (
                Refused,
                RunResultUnavailable,
                ResultIdentityMismatch,
                ResultTooLarge,
                DatabaseSnapshotRejected,
                DatabaseWriterRejected,
                NativeReadUnavailable,
                RetentionSnapshotError,
                ApprovalCostOverflow,
                ValueError,
                OSError,
                httpx.HTTPError,
                *WRITER_ENTRY_NATIVE_ERRORS,
            ) as error:
                if isinstance(error, Refused) and error.code != Code.CONFLICT:
                    raise
                unavailable = error if isinstance(error, RunResultUnavailable) else None
                for result in settled:
                    if isinstance(result, SessionRefused) or (
                        isinstance(result, Refused) and result.code != Code.CONFLICT
                    ):
                        raise result from None
                    if isinstance(result, RunResultUnavailable):
                        unavailable = result
                    elif isinstance(result, Observation) and result not in observations:
                        observations.append(result)
                if unavailable is not None:
                    await self.store_failure(checkpoint("failed"), previous=current)
                    raise unavailable from None
                if isinstance(error, TimeoutError):
                    final = checkpoint("timeout")
                elif isinstance(error, ValueError | OSError | httpx.HTTPError):
                    final = checkpoint("failed")
                else:
                    raise
            await self.store_entry(final, previous=current)
            return final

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
            matrix = previous.matrix
            if previous.action == "matrix_run" and matrix and matrix.state == "running":
                matrix = MatrixReport.model_validate(
                    {**matrix.model_dump(), "state": "cancelled"}
                )
            elif (
                previous.action == "benchmark"
                and comparison
                and comparison.state == "running"
            ):
                comparison = _cancel_comparison(comparison, "stopped")
            else:
                raise Refused()
            cancelled = ReviewEntry.model_validate(
                {**previous.model_dump(), "matrix": matrix, "comparison": comparison}
            )
            if not await store.replace_entry(
                writer,
                access.selected.id,
                previous.key,
                saved[0].document,
                _encode(cancelled),
                access.now,
            ):
                raise Refused()
            entry = ReviewEntry.model_validate(
                {
                    **self.entry.model_dump(),
                    "benchmark_key": previous.key,
                    "sources": previous.sources,
                    "expires_at": previous.expires_at,
                    "comparison": comparison,
                    "matrix": matrix,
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
        for task in access.routes.inflight.pop((access.selected.id, previous.key), []):
            task.cancel()
        return entry

    async def execute(self) -> ReviewReceipt:
        access = self.access
        selected = access.selected
        operation = self.command.operation
        if isinstance(operation, ConfigureJudge):
            return await configure(self, operation)
        if isinstance(operation, (JudgePreflight, JudgeRun, JudgeCalibrate)):
            return await JudgeReview(self, operation).execute()
        if isinstance(operation, GraphDraft) and not permits(
            access.principal, access.namespace, NamespaceOperation.APPROVE
        ):
            raise Refused(Code.FORBIDDEN)
        prepared = None
        remark = None
        matrix = None
        async with access.routes.results.database.read_snapshot(
            deadline=access.deadline
        ) as reader:
            saved = await store.entries(
                reader, selected.id, access.now, key=self.command.key
            )
            if saved:
                digest = saved[0].digest
                if digest != self.digest and digest != _legacy_command_digest(
                    self.entry.actor_digest, self.command
                ):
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
                    review=sample.review,
                )
                return ReviewReceipt(
                    run_id=self.entry.run_id, key=self.entry.key, draft=draft
                )
            if isinstance(operation, MatrixRequest):
                matrix = await prepare_matrix(
                    reader,
                    access.namespace,
                    selected,
                    operation,
                    access.now,
                    access.routes.benchmark_provider,
                    access.routes.preview_key,
                    self.entry.actor_digest,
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
                if (
                    operation.action == "benchmark"
                    and operation.plan_digest != prepared.preview.plan_digest
                ):
                    prepared = await self._legacy_benchmark(reader, operation, prepared)
        if isinstance(operation, Remark):
            if remark is None:
                raise Refused()
            await self.store_entry(remark)
            result = remark
        elif isinstance(operation, Assess):
            result = await self.assess(operation)
        elif isinstance(operation, MatrixRequest):
            if matrix is None:
                raise Refused()
            result = await self.include(matrix.sources).matrix(operation, matrix)
        elif isinstance(operation, Stop):
            result = await self.stop(operation)
        elif isinstance(operation, Matrix):
            if prepared is None:
                raise Refused()
            result, _, _ = await self.include(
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
    installation: JudgeInstallation | None = None
    benchmark_provider: BenchmarkProvider | None = None
    inflight: dict[tuple[str, str], list[asyncio.Task[Observation]]] = field(
        default_factory=dict[tuple[str, str], list[asyncio.Task[Observation]]]
    )
    preview_key: bytes = field(default_factory=lambda: token_bytes(32), repr=False)
    matrix_slot: asyncio.Lock = field(default_factory=asyncio.Lock)
    judge_slot: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def post_timeout(self) -> int:
        if isinstance(self.provider, PersonalProvider):
            return PERSONAL_POST_SECONDS
        if self.installation:
            return 15
        return 12 if self.benchmark_provider else 5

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
        timer = asyncio.timeout(None)
        return await bounded_run_read(
            request,
            FINISHED,
            partial(self.handle, ns, run, request, data, timer),
            timer=timer,
            timeout_seconds=self.post_timeout if request.method == "POST" else 5,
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
        timer: asyncio.Timeout,
        deadline: float,
        scoped: asyncio.Event,
        body: asyncio.Future[bool],
    ) -> tuple[Response, int]:
        scoped.set()
        unavailable: Response | None = None
        try:
            async with timer:
                timer.reschedule(deadline)
                if not await body:
                    if request.method == "POST":
                        return _invalid_review(review_size_error()), 0
                    return refusal(Code.VALIDATION), 0
                content: bytes | None = None
                deadline_at = None
                principal = current_exchange().principal
                if principal is None:
                    raise Refused(Code.UNAUTHENTICATED)
                command = (
                    ReviewCommand.decode(data) if request.method == "POST" else None
                )
                if command and isinstance(
                    command.operation, (JudgePreflight, JudgeRun, JudgeCalibrate)
                ):
                    unavailable = Response(
                        ReviewReceipt(
                            run_id=run,
                            key=command.key,
                            judge=JudgeReport(
                                action=command.operation.action, status="unavailable"
                            ),
                        ).model_dump_json(),
                        media_type="application/json",
                    )
                async with self.results.database.read_snapshot(
                    deadline=deadline
                ) as reader:
                    target = await authorized_run(
                        reader, ns, run, NamespaceOperation.READ, denied=Code.NOT_FOUND
                    )
                    if isinstance(target, Response):
                        return unavailable or target, 0
                    selected = await review_source(reader, *target)
                    access = Access(
                        self, request, principal, target[0], selected, timer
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
                        if view.can_review and view.outcomes:
                            rule = await contract(reader, access.namespace, selected)
                            if isinstance(rule, ReviewRule):
                                settings = (
                                    await preference(reader, access, rule)
                                ).settings
                                view = RunReview.model_validate(
                                    {**view.model_dump(), "judge_settings": settings}
                                )
                        if (
                            self.installation
                            and access.operator
                            and access.transcripts
                            and view.can_review
                            and selected.eligible(access.now)
                        ):
                            policy = self.installation.policy(access.namespace)
                            view = RunReview.model_validate(
                                {
                                    **view.model_dump(),
                                    "configurable_judge": bool(
                                        policy.targets
                                        and any(
                                            source not in ("step_input", "step_output")
                                            for source in policy.sources
                                        )
                                    ),
                                }
                            )
                        if view.can_review and self.benchmark_provider:
                            view = RunReview.model_validate(
                                {
                                    **view.model_dump(),
                                    "matrix_profiles": self.benchmark_provider.profiles,
                                }
                            )
                        deadline_at = view.evidence_expires_at
                        content = view.model_dump_json().encode()
                    elif not access.operator or not access.transcripts:
                        raise Refused(Code.FORBIDDEN)
                    elif not selected.eligible(access.now):
                        raise Refused(Code.NOT_FOUND)
                await access.current()
                if command is not None:
                    actor = sha256(principal.owner.encode()).hexdigest()
                    digest = _command_digest(actor, command)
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
                    if receipt.judge:
                        deadline_at = receipt.judge.evidence_expires_at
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
            if unavailable and error.code in (Code.NOT_FOUND, Code.FORBIDDEN):
                return unavailable, 0
            return refusal(error.code), 0
        except (TimeoutError, ResultTooLarge, ApprovalCostOverflow):
            return unavailable or refusal(Code.CONFLICT, READ_BUDGET), 0
        except (
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            NativeReadUnavailable,
            RunResultUnavailable,
            RetentionSnapshotError,
        ):
            return unavailable or refusal(Code.UNAVAILABLE), 0
        except (ResultIdentityMismatch, IntegrityError, SettingsConflict):
            return unavailable or refusal(Code.CONFLICT), 0
        except ValueError:
            return refusal(Code.VALIDATION), 0
