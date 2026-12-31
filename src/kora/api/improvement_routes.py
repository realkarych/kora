from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.review_checks import evidence_digest, fixture_inputs
from kora.api.review_contract import read_contract, review_source
from kora.api.review_history import Group, cause_groups, unpack
from kora.api.review_matrix import Prepared, recordings
from kora.db import run_reviews as store
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.protection import lock_protection_graph
from kora.engine.eval_causes import GraphChangeEvidence
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_version_identity import (
    CheckedGraphVersionIdentity,
    GraphVersionIdentityLimits,
    GraphVersionPin,
    graph_version_read_hash_bytes,
    read_graph_version_identity,
)
from kora.engine.improvement_proposals import check_graph_edit, improvement_id
from kora.models.improvement import GraphDraft, GraphPullRequest, Proposal, Propose
from kora.models.run_result import RunResult
from kora.models.run_review import Assessment, Matrix, ReviewEntry, ReviewInputError

LIMITS = GraphVersionIdentityLimits(262144, graph_version_read_hash_bytes(262144))


async def _graph(
    reader: AsyncConnection, ns: str, source: store.ReviewSource
) -> CheckedGraphVersionIdentity:
    graph = source.graph
    row = await acquire_graph_version(
        reader,
        ns,
        graph.graph_id,
        graph.version_id,
        max_encoded_bytes=LIMITS.max_encoded_bytes,
    )
    if row is None:
        raise ValueError("missing graph version")
    pin = GraphVersionPin(graph.graph_id, graph.version_id, source.contract_digest)
    checked = read_graph_version_identity(row, pin, limits=LIMITS)
    if object_at(checked.values.ir, ["graph"]).get("id") != graph.name:
        raise ValueError("unexpected published graph identity")
    return checked


async def propose(
    reader: AsyncConnection,
    ns: str,
    group: Group,
    prepared: Prepared,
    request: Propose,
) -> tuple[Proposal, GraphChangeEvidence]:
    key = group.review.group.key
    if (
        request.plan_digest != prepared.preview.plan_digest
        or group.view.cause_id != request.cause_id
        or group.checker is not None
        and group.checker != prepared.preview.checker
        or not group.review.group.qualifies(request.min_tasks, request.severe_reason)
    ):
        raise ValueError("unconfirmed threshold or verification plan")
    plan = prepared.plan
    evidence = group.review.for_graph_change(
        plan.cases[0], plan.cases[1:], plan.checker_sha256, kind=request.kind
    )
    if any(
        recording.baseline_run_id in group.view.runs
        for control in request.cases[1:]
        for recording in recordings(control)
    ):
        raise ValueError("control repeats must be independent")
    edit = evidence.checked_edit()
    if group.rule is None or edit not in group.view.allowed_changes:
        raise ValueError("unsupported improvement")
    first = request.cases[0]
    before = await _graph(reader, ns, prepared.inputs[first.example.run_id].source)
    after = await _graph(reader, ns, prepared.inputs[first.candidate_run_id].source)
    edit = check_graph_edit(before, after, group.rule, key.step, edit)
    proposal = Proposal(
        improvement_id=improvement_id(
            key.task_class, key.version_id, key.step, key.reason
        ),
        cause_id=request.cause_id,
        confirmed_by=evidence.confirmed_by,
        min_tasks=request.min_tasks,
        severe_reason=request.severe_reason,
        edit=edit,
        step=key.step,
        target=evidence.example.case_id,
        controls=tuple(c.case_id for c in evidence.controls),
        control_tasks=tuple(c.task_id for c in evidence.controls),
        checker_sha256=evidence.checker_sha256,
        plan_digest=request.plan_digest,
        baseline=key.version_id,
        candidate=plan.candidates[0].version_id,
        baseline_ir_sha256=before.ir_digest,
        candidate_ir_sha256=after.ir_digest,
        repeats=plan.repeats,
    )
    return proposal, evidence


def proposal_request(previous: Proposal, request: Matrix | GraphDraft) -> Propose:
    return Propose(
        action="propose",
        cause_id=previous.cause_id,
        cases=request.cases,
        soft_usd=request.soft_usd,
        kind=previous.edit.kind,
        plan_digest=previous.plan_digest,
        min_tasks=previous.min_tasks,
        severe_reason=previous.severe_reason,
    )


async def graph_draft(
    reader: AsyncConnection,
    ns: str,
    selected: store.ReviewSource,
    now: datetime,
    group: Group,
    prepared: Prepared,
    request: GraphDraft,
    reviewer: str,
    verified_at: datetime,
) -> tuple[GraphPullRequest, GraphChangeEvidence]:
    rows = await store.entries(reader, selected.id, now, key=request.proposal_key)
    entry = unpack(rows[0], selected) if rows else None
    if (
        not entry
        or entry.action != "propose"
        or not entry.proposal
        or entry.proposal.cause_id != request.cause_id
        or entry.at > verified_at
    ):
        raise ValueError("missing graph proposal")
    previous = entry.proposal
    if reviewer in (entry.actor_digest, previous.confirmed_by):
        raise ValueError("independent review required")
    current, proof = await propose(
        reader, ns, group, prepared, proposal_request(previous, request)
    )
    if current != previous:
        raise ValueError("proposal evidence changed")
    return GraphPullRequest(
        proposal_key=entry.key,
        proposal=current,
        branch="kora/improvement/" + current.improvement_id,
        title=f"{group.view.task_class} / {current.step} - {current.edit.rule}",
    ), proof


async def _entries(
    reader: AsyncConnection, source: store.ReviewSource, now: datetime
) -> tuple[ReviewEntry, ...]:
    return tuple(
        unpack(row, source)
        for row in await store.entries(reader, source.id, now)
        if row.document
    )


def _require_task(entries: tuple[ReviewEntry, ...], task: str) -> None:
    for entry in entries:
        previous = entry.remark or entry.assessment
        if previous and previous.task_id != task:
            raise ValueError("inconsistent task identity")


async def assessed_targets(
    reader: AsyncConnection,
    prepared: Prepared,
    group: Group,
    sample: tuple[str, ...],
    now: datetime,
) -> tuple[str, ...]:
    names: list[str] = []
    for recording in recordings(prepared.pairs[0]):
        for name in (recording.baseline_run_id, recording.candidate_run_id):
            if name in sample:
                assessed = name in group.assessed_runs
            else:
                entries = await _entries(reader, prepared.inputs[name].source, now)
                assessed = any(row.assessment for row in entries)
            if assessed:
                names.append(name)
    return tuple(names)


def _latest_assessments(entries: tuple[ReviewEntry, ...]) -> tuple[Assessment, ...]:
    latest: dict[str | None, datetime] = {}
    for entry in entries:
        if entry.assessment:
            attempt = entry.assessment.attempt_id
            latest[attempt] = max(entry.at, latest.get(attempt, entry.at))
    return tuple(
        row.assessment
        for row in entries
        if row.assessment and row.at == latest[row.assessment.attempt_id]
    )


@dataclass(frozen=True)
class TargetResult:
    attempt: str
    step: str
    evidence: str


@dataclass(frozen=True)
class ImprovementVerification:
    prepared: Prepared
    targets: dict[str, TargetResult] = field(default_factory=dict[str, TargetResult])

    def observe(self, name: str, result: RunResult | None) -> None:
        if result is not None:
            example = self.prepared.plan.cases[0]
            sample = self.prepared.inputs[name].sample
            self.targets[name] = TargetResult(
                result.attempt_id,
                result.node_path,
                evidence_digest(sample, result, example.expected),
            )

    def check_target(
        self, group: Group, name: str, entries: tuple[ReviewEntry, ...]
    ) -> None:
        observed = self.targets.get(name)
        assessments = _latest_assessments(entries)
        if len({(row.check, row.reason) for row in assessments}) > 1:
            raise ValueError("conflicting target assessments")
        for assessment in assessments:
            if (
                observed is None
                or assessment.evidence != observed.evidence
                or assessment.attempt_id != observed.attempt
                or assessment.step != observed.step
                or assessment.step != group.view.step
                or assessment.checker != self.prepared.preview.checker
            ):
                raise ValueError("target differs from recorded assessment")

    async def check_recordings(
        self,
        writer: AsyncConnection,
        ns: str,
        group: Group,
        sources: dict[str, store.ReviewSource],
        sampled: dict[str, tuple[ReviewEntry, ...]],
        now: datetime,
    ) -> None:
        controls = self.prepared.pairs[1:]
        fixtures = {pair.example.conditions.fixture_sha256 for pair in controls}
        for run in group.view.runs:
            _, digest = await fixture_inputs(writer, ns, sources[run])
            if digest in fixtures:
                raise ValueError("control repeats an affected fixture")
        for index, pair in enumerate(self.prepared.pairs):
            for recording in recordings(pair):
                for name in (recording.baseline_run_id, recording.candidate_run_id):
                    if index and name in group.view.runs:
                        raise ValueError("control repeats an affected run")
                    source = self.prepared.inputs[name].source
                    entries = sampled.get(name)
                    if entries is None:
                        entries = await _entries(writer, source, now)
                    if await store.history_truncated(
                        writer, source.id, now, len(entries)
                    ):
                        raise ReviewInputError(
                            ("operation", "cases", index),
                            "Review history must be complete and readable. "
                            "Choose recordings with at most "
                            f"{store.ENTRY_LIMIT} retained entries.",
                        )
                    _require_task(entries, pair.example.task_id)
                    if index == 0:
                        self.check_target(group, name, entries)


async def guard_review(
    writer: AsyncConnection,
    ns: str,
    selected: store.ReviewSource,
    now: datetime,
    entry: ReviewEntry,
    verification: ImprovementVerification | None,
) -> None:
    if entry.action not in (
        "assess",
        "remark",
        "confirm",
        "reject",
        "propose",
        "graph_draft",
        "handoff",
    ):
        return
    if (
        await lock_protection_graph(writer, ns, selected.graph.graph_id)
        != selected.graph.name
    ):
        raise ValueError("graph unavailable")
    signal = entry.remark or entry.assessment
    if signal:
        _require_task(await _entries(writer, selected, now), signal.task_id)
        return
    if not entry.cause_id:
        raise ValueError("missing cause")
    records: list[ReviewEntry] = []
    sources: dict[str, store.ReviewSource] = {}
    sampled: dict[str, tuple[ReviewEntry, ...]] = {}
    for identity in await store.recent(writer, ns, selected):
        item = await review_source(writer, ns, identity)
        if item.eligible(now):
            run_id = "run_" + identity
            sources[run_id] = item
            sampled[run_id] = await _entries(writer, item, now)
            records.extend(sampled[run_id])
    records.sort(key=lambda row: (row.at, row.action == "reject"), reverse=True)
    rule, graph = await read_contract(writer, ns, selected)
    latest = cause_groups(selected.graph.name, records, rule, graph).get(entry.cause_id)
    if not latest or entry.run_id not in latest.view.runs:
        raise ValueError("cause changed")
    if entry.action in ("confirm", "reject"):
        return
    if latest.review.status != "confirmed":
        raise ValueError("cause is no longer confirmed")
    if verification is None:
        raise ValueError("missing verification evidence")
    if entry.action == "propose" and len(sampled[entry.run_id]) + 2 > store.ENTRY_LIMIT:
        raise ReviewInputError(
            ("operation", "cases", 0),
            "The target run needs room for both the proposal and benchmark. "
            f"Choose a confirmed target with at most {store.ENTRY_LIMIT - 2} "
            "retained entries and preview the plan again.",
        )
    await verification.check_recordings(writer, ns, latest, sources, sampled, now)
    if entry.action in ("propose", "graph_draft"):
        proposal = entry.graph_draft.proposal if entry.graph_draft else entry.proposal
        if not proposal or proposal.confirmed_by != latest.review.reviewer_id:
            raise ValueError("confirmation changed")
        await store.claim_improvement(
            writer,
            selected,
            proposal.improvement_id,
            entry.action,
            now,
            entry.expires_at,
        )
