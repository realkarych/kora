import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from time import perf_counter

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.benchmark_graph import IsolatedGraph, isolated_graph, matches
from kora.api.benchmark_provider import BenchmarkProvider, Inference
from kora.api.review_checks import (
    Checked,
    Fixture,
    check,
    fixture,
    verify_example,
)
from kora.api.review_contract import Legacy, review_source
from kora.api.review_history import events
from kora.api.review_matrix import ISOLATION, RunId
from kora.api.run_cost_route import cost_tree
from kora.db import run_reviews as store
from kora.db.run_cost import read_attempt_costs
from kora.db.run_event_reads import run_event_scope
from kora.engine.eval_benchmark import (
    Benchmark,
    GraphVariant,
    PlainCode,
    Trial,
    TrialInput,
    TrialLimits,
)
from kora.engine.eval_costs import Effort
from kora.ir.cost import format_money
from kora.ir.standard_schema_policy import SchemaDomain
from kora.models.graphs import OpaqueObject
from kora.models.live_benchmark import (
    MatrixProfile,
    MatrixReport,
    MatrixRequest,
    MatrixVariant,
    PreflightCell,
)
from kora.models.run_result import RunResult
from kora.protocols.eval_cases import ReviewedCase


@dataclass(frozen=True)
class Cell:
    inputs: TrialInput
    sample: Fixture
    case: ReviewedCase
    preflight: PreflightCell
    profile: MatrixProfile | None
    graph: IsolatedGraph | None
    recording: store.ReviewSource | None
    minutes: int | None
    known: str | None
    tokens: int | None
    latency: float | None
    attempts: int
    events: int


@dataclass(frozen=True)
class PreparedMatrix:
    plan: Benchmark
    preview: MatrixReport
    sources: tuple[store.ReviewSource, ...]
    cells: tuple[Cell, ...]


@dataclass(frozen=True)
class Observation:
    trial: Trial
    known: str | None
    tokens: int | None
    latency: float | None


def _data(sample: Fixture) -> OpaqueObject:
    if sample.review:
        if sample.params is None:
            raise ValueError("missing reviewed input")
        return OpaqueObject(sample.params)
    if sample.ci:
        return OpaqueObject(sample.ci.model_dump())
    if sample.checkout is None:
        raise ValueError("unsupported live inputs")
    return OpaqueObject(sample.checkout)


def _hash(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def _variant(
    variant: MatrixVariant, profile: MatrixProfile | None, graph: IsolatedGraph | None
) -> GraphVariant:
    return GraphVariant(
        variant_id=variant.variant_id,
        version_id=variant.version_id,
        prompt_sha256=_hash(
            (graph.prompt if graph else "")
            + (profile.model_dump_json() if profile else "")
        ),
        skills_sha256=tuple(_hash(skill) for skill in profile.skills)
        if profile
        else (),
        model=profile.model if profile else "unverified",
        harness=profile.harness if profile else "recorded",
    )


async def prepare_matrix(
    reader: AsyncConnection,
    ns: str,
    selected: store.ReviewSource,
    request: MatrixRequest,
    now: datetime,
    provider: BenchmarkProvider | None,
    preview_key: bytes,
    actor: str,
) -> PreparedMatrix:
    if request.cases[0].run_id != "run_" + selected.id:
        raise ValueError("missing anchor")
    sources: dict[str, store.ReviewSource] = {}
    samples: dict[str, Fixture] = {}

    async def load(name: str) -> store.ReviewSource:
        if name not in sources:
            identity = RunId.validate_python(name)[4:]
            if not await run_event_scope(reader, ns, identity):
                raise ValueError("unavailable run")
            item = await review_source(reader, ns, identity)
            if not item.eligible(now) or item.graph.graph_id != selected.graph.graph_id:
                raise ValueError("unavailable source")
            sources[name] = item
            samples[name] = await fixture(reader, ns, item)
        return sources[name]

    for case in request.cases:
        source = await load(case.run_id)
        sample = samples[case.run_id]
        if source.graph != selected.graph:
            raise ValueError("case pins changed")
        verify_example(source, sample, case)
    first = samples[request.cases[0].run_id]
    rule = first.review or Legacy(first.task)
    profiles = (
        {p.name: p for p in provider.profiles}
        if provider and request.mode == "live"
        else {}
    )
    graphs: dict[str, IsolatedGraph | None] = {}
    variants: list[GraphVariant] = []
    for column in request.variants:
        version = column.version_id
        if request.mode == "live" and version not in graphs:
            try:
                graphs[version] = await isolated_graph(
                    reader, ns, selected, version, rule
                )
            except ValueError:
                graphs[version] = None
        variants.append(
            _variant(column, profiles.get(column.profile or ""), graphs.get(version))
        )
    plan = Benchmark(
        mode="fresh" if request.mode == "live" else "recorded",
        limits=TrialLimits.model_validate(request.limits.model_dump()),
        estimated_usd=None,
        cases=request.cases,
        repeats=request.repeats,
        isolation=ISOLATION,
        checker_sha256=first.checker_sha256,
        plain=PlainCode(variant_id="code", code_sha256=first.plain_sha256)
        if request.plain
        else None,
        current=variants[0],
        candidates=tuple(variants[1:]),
        without_step=None,
    )
    cells: list[Cell] = []
    inputs = {(i.case_id, i.repeat, i.variant.variant_id): i for i in plan.inputs()}
    columns = {v.variant_id: v for v in request.variants}
    for index, case in enumerate(request.cases):
        sample = samples[case.run_id]
        for repeat in range(1, request.repeats + 1):
            offset = index * request.repeats + repeat - 1
            for variant in plan.variants:
                name = variant.variant_id
                column = columns.get(name)
                minutes = (
                    column.human_minutes[offset]
                    if column and column.human_minutes
                    else None
                )
                profile = graph = recording = None
                attempts, count = 1, 0
                issue = None
                price: str | None = "0"
                known: str | None = "0"
                tokens: int | None = 0
                latency: float | None = None
                if column and request.mode == "recorded":
                    run_id = column.recordings[offset]
                    recording = await load(run_id)
                    costs = await read_attempt_costs(reader, ns, recording.id)
                    journal, partial = await events(reader, ns, recording.id)
                    attempts, count = max(1, len(costs)), len(journal)
                    if (
                        recording.graph.version_id != column.version_id[3:]
                        or samples[run_id] != sample
                    ):
                        issue = "recording_mismatch"
                    elif (
                        partial
                        or attempts > plan.limits.max_attempts
                        or count > plan.limits.max_events
                    ):
                        issue = "recording_limit"
                    cost = cost_tree(run_id, now, costs).cost
                    price, known = cost.usd_estimate, cost.known_usd_estimate
                    tokens = (
                        sum(
                            m.input_tokens
                            + m.cached_input_tokens
                            + m.cache_creation_tokens
                            + m.output_tokens
                            for m in cost.models
                        )
                        if cost.models
                        and cost.completeness == "complete"
                        and all(
                            not {
                                "input_tokens",
                                "cached_input_tokens",
                                "cache_creation_tokens",
                                "output_tokens",
                            }.intersection(m.unknown_token_fields)
                            for m in cost.models
                        )
                        else None
                    )
                    start = next(
                        (e.at for e in journal if e.kind == "run.started"), None
                    )
                    end = next(
                        (
                            e.at
                            for e in journal
                            if e.kind
                            in ("run.succeeded", "run.failed", "run.cancelled")
                        ),
                        None,
                    )
                    if start and end and end >= start:
                        latency = (end - start).total_seconds() * 1000
                elif column:
                    graph = graphs[column.version_id]
                    profile = profiles.get(column.profile or "")
                    if not profile:
                        issue = "profile_unavailable"
                    elif not graph:
                        issue = "unsupported_graph"
                    elif not matches(
                        _data(sample), graph.params, SchemaDomain.PARAMETERS
                    ):
                        issue = "input_mismatch"
                    known = price = profile.estimated_usd if profile else None
                    count = 1
                preflight = PreflightCell(
                    case_id=case.case_id,
                    repeat=repeat,
                    variant_id=name,
                    issue=issue,
                    usd_estimate=price,
                )
                cells.append(
                    Cell(
                        inputs[case.case_id, repeat, name],
                        sample,
                        case,
                        preflight,
                        profile,
                        graph,
                        recording,
                        minutes,
                        known,
                        tokens,
                        latency,
                        attempts,
                        count,
                    )
                )
    subtotal = sum((Decimal(c.known) for c in cells if c.known is not None), Decimal(0))
    known_usd = (
        format_money(subtotal) if any(c.known is not None for c in cells) else None
    )
    total = (
        known_usd if all(c.preflight.usd_estimate is not None for c in cells) else None
    )
    digest = _hash(
        "|".join(
            (
                request.model_dump_json(
                    exclude={
                        "action",
                        "authorize_spend",
                        "plan_digest",
                        "accept_unknown_or_over",
                    }
                ),
                plan.fingerprint,
                provider.identity if provider and request.mode == "live" else "",
                *(item.deployment_digest for item in sources.values()),
                *(g.deployment_digest for g in graphs.values() if g),
                *(c.preflight.model_dump_json() for c in cells),
                str(known_usd),
            )
        )
    )
    preview = MatrixReport(
        mode=request.mode,
        state="preview",
        plan_digest=hmac.new(
            preview_key, (actor + digest).encode(), sha256
        ).hexdigest(),
        baseline=plan.current.variant_id,
        checker=first.checker,
        limits=request.limits,
        repeats=plan.repeats,
        trials=plan.workload.trials,
        with_model=plan.workload.with_model,
        without_model=plan.workload.without_model,
        soft_usd=request.soft_usd,
        usd_estimate=total,
        known_usd=known_usd,
        budget="unknown"
        if total is None
        else "unset"
        if request.soft_usd is None
        else "over"
        if subtotal > Decimal(request.soft_usd)
        else "within",
        preflight=tuple(c.preflight for c in cells),
    )
    return PreparedMatrix(plan, preview, tuple(sources.values()), tuple(cells))


async def observe(
    prepared: PreparedMatrix,
    cell: Cell,
    provider: BenchmarkProvider | None,
    read: Callable[[store.ReviewSource, Fixture], Awaitable[RunResult | None]],
) -> Observation:
    start = perf_counter()
    price, known, tokens = cell.preflight.usd_estimate, cell.known, cell.tokens
    expected = cell.case.expected
    checked: Checked
    if isinstance(cell.inputs.variant, PlainCode):
        checked = check(cell.sample, expected, None, plain=True)
    elif cell.recording and prepared.preview.mode == "recorded":
        checked = check(
            cell.sample,
            expected,
            await read(cell.recording, cell.sample),
            failed=cell.recording.status == "failed",
        )
    elif (
        prepared.preview.mode == "live"
        and provider
        and cell.graph
        and cell.profile
        and isinstance(cell.inputs.variant, GraphVariant)
    ):
        request = Inference(
            profile=cell.profile,
            version_id=cell.inputs.variant.version_id,
            deployment_digest=cell.graph.deployment_digest,
            prompt=cell.graph.prompt,
            data=_data(cell.sample),
            output_schema=cell.graph.output,
        )
        reply = await provider.infer(request)
        if (
            reply.request_digest != request.digest
            or reply.model != cell.profile.model
            or reply.harness != cell.profile.harness
            or reply.output_tokens > 512
        ):
            raise ValueError("unbound reply")
        price = known = None if cell.profile.subscription else reply.usd_estimate
        tokens = reply.input_tokens + reply.output_tokens
        checked = (
            check(cell.sample, expected, reply.output)
            if matches(reply.output, cell.graph.output, SchemaDomain.OUTPUT)
            else Checked("fail", "invalid_output", "abstain")
        )
    else:
        raise ValueError("invalid trial")
    latency = cell.latency if cell.recording else (perf_counter() - start) * 1000
    trial = Trial(
        trial_id="slot." + str(prepared.cells.index(cell)),
        benchmark_sha256=prepared.plan.fingerprint,
        inputs=cell.inputs,
        checker_sha256=prepared.plan.checker_sha256,
        observed=checked.observed,
        hard_check=checked.check if checked.check in ("pass", "fail") else None,
        defect="masked"
        if checked.reason in ("fixed_delay", "short_timeout")
        else "preserved"
        if checked.observed
        else None,
        effort=Effort(
            human_minutes=Decimal(cell.minutes) if cell.minutes is not None else None,
            execution_usd=price,
            verification_usd="0",
            judge_usd="0",
            improvement_usd="0",
            experiment_usd="0",
        ),
        attempts=cell.attempts,
        events=cell.events,
        elapsed_seconds=0,
        model_calls=int(cell.profile is not None),
        judge_calls=0,
    )
    return Observation(trial, known, tokens, latency)
