from dataclasses import dataclass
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
from kora.models.run_review import ReviewEntry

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
        or entry.at > verified_at
    ):
        raise ValueError("missing graph proposal")
    previous = entry.proposal
    if reviewer in (entry.actor_digest, previous.confirmed_by):
        raise ValueError("independent review required")
    current, proof = await propose(
        reader,
        ns,
        group,
        prepared,
        Propose(
            action="propose",
            cause_id=request.cause_id,
            cases=request.cases,
            soft_usd=request.soft_usd,
            kind=previous.edit.kind,
            plan_digest=previous.plan_digest,
            min_tasks=previous.min_tasks,
            severe_reason=previous.severe_reason,
        ),
    )
    if current != previous:
        raise ValueError("proposal evidence changed")
    return GraphPullRequest(
        proposal_key=entry.key,
        proposal=current,
        branch="kora/improvement/" + current.improvement_id,
        title=f"{group.view.task_class} / {current.step} - {current.edit.rule}",
    ), proof


async def _require_task(
    writer: AsyncConnection, source: store.ReviewSource, now: datetime, task: str
) -> None:
    for row in await store.entries(writer, source.id, now):
        if row.document:
            entry = unpack(row, source)
            previous = entry.remark or entry.assessment
            if previous and previous.task_id != task:
                raise ValueError("inconsistent task identity")


@dataclass(frozen=True)
class ImprovementVerification:
    prepared: Prepared
    attempt: str | None
    step: str | None
    evidence: str | None

    @classmethod
    def from_result(
        cls, prepared: Prepared, result: RunResult | None
    ) -> "ImprovementVerification":
        if result is None:
            return cls(prepared, None, None, None)
        example = prepared.plan.cases[0]
        sample = prepared.inputs[example.run_id].sample
        return cls(
            prepared,
            result.attempt_id,
            result.node_path,
            evidence_digest(sample, result, example.expected),
        )

    def check_target(self, group: Group, records: list[ReviewEntry]) -> None:
        target = self.prepared.plan.cases[0]
        for entry in records:
            assessment = entry.assessment
            if entry.run_id != target.run_id or assessment is None:
                continue
            if (
                self.evidence is None
                or assessment.evidence != self.evidence
                or assessment.attempt_id != self.attempt
                or assessment.step != self.step
                or assessment.step != group.view.step
                or assessment.task_id != target.task_id
                or assessment.checker != self.prepared.preview.checker
            ):
                raise ValueError("target differs from recorded assessment")

    async def check_controls(
        self,
        writer: AsyncConnection,
        ns: str,
        group: Group,
        sources: dict[str, store.ReviewSource],
        now: datetime,
    ) -> None:
        controls = self.prepared.pairs[1:]
        fixtures = {pair.example.conditions.fixture_sha256 for pair in controls}
        for run in group.view.runs:
            _, digest = await fixture_inputs(writer, ns, sources[run])
            if digest in fixtures:
                raise ValueError("control repeats an affected fixture")
        for pair in controls:
            for recording in recordings(pair):
                for name in (recording.baseline_run_id, recording.candidate_run_id):
                    if name in group.view.runs:
                        raise ValueError("control repeats an affected run")
                    source = self.prepared.inputs[name].source
                    await _require_task(writer, source, now, pair.example.task_id)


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
        await _require_task(writer, selected, now, signal.task_id)
        return
    if not entry.cause_id:
        raise ValueError("missing cause")
    records: list[ReviewEntry] = []
    sources: dict[str, store.ReviewSource] = {}
    for identity in await store.recent(writer, ns, selected):
        item = await review_source(writer, ns, identity)
        if item.eligible(now):
            sources["run_" + identity] = item
            records.extend(
                unpack(row, item)
                for row in await store.entries(writer, identity, now)
                if row.document
            )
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
    verification.check_target(latest, records)
    await verification.check_controls(writer, ns, latest, sources, now)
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
