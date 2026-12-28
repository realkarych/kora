from typing import Annotated, Literal

from pydantic import Field, StrictInt

from kora.ir.cost import Money
from kora.models.errors import WireRecord
from kora.models.run_events import AttemptIdentity, RunIdentity
from kora.models.runs import GraphVersionReference
from kora.protocols.eval_cases import Reference, ReviewedCase
from kora.protocols.identity import Sha256
from kora.protocols.improvement import ChangeKind, GraphEdit


class Remark(WireRecord):
    action: Literal["remark"]
    task_id: Reference
    attempt_id: AttemptIdentity
    reason: Annotated[str, Field(min_length=1, max_length=128)]
    intervention_id: Reference | None = None


class ReviewRemark(WireRecord):
    task_id: Reference
    attempt_id: AttemptIdentity
    reason: Reference
    step: Reference
    outcome: Literal["succeeded", "failed", "succeeded_with_rework"]
    intervention_id: Reference | None
    evidence: Sha256


class Finding(WireRecord):
    owner: Literal["graph_owner"]
    refusal_reason: Literal["unsupported_task_class", "no_bounded_change"]


Minutes = Annotated[StrictInt, Field(ge=0, le=10080)]
EffortMinutes = tuple[Minutes, Minutes, Minutes]


class Recording(WireRecord):
    baseline_run_id: RunIdentity
    candidate_run_id: RunIdentity
    human_minutes: EffortMinutes | None = None


class Pair(WireRecord):
    example: ReviewedCase
    candidate_run_id: RunIdentity
    human_minutes: EffortMinutes | None = None
    additional: Annotated[tuple[Recording, ...], Field(max_length=2)] = ()


class VerificationCases(WireRecord):
    cause_id: Sha256
    cases: Annotated[tuple[Pair, ...], Field(min_length=2, max_length=8)]
    soft_usd: Money | None = None


class Propose(VerificationCases):
    action: Literal["propose"]
    kind: ChangeKind
    plan_digest: Sha256
    min_tasks: Annotated[StrictInt, Field(ge=2, le=8)] = 2
    severe_reason: Reference | None = None


class GraphDraft(VerificationCases):
    action: Literal["graph_draft"]
    proposal_key: Reference
    benchmark_key: Reference


class Proposal(WireRecord):
    improvement_id: Sha256
    cause_id: Sha256
    confirmed_by: Sha256
    min_tasks: StrictInt
    severe_reason: Reference | None
    edit: GraphEdit
    step: Reference
    target: Reference
    controls: tuple[Reference, ...]
    control_tasks: tuple[Reference, ...]
    checker_sha256: Sha256
    plan_digest: Sha256
    baseline: GraphVersionReference
    candidate: GraphVersionReference
    baseline_ir_sha256: Sha256
    candidate_ir_sha256: Sha256
    repeats: StrictInt


class GraphPullRequest(WireRecord):
    kind: Literal["graph_improvement"] = "graph_improvement"
    state: Literal["draft"] = "draft"
    publication: Literal["local_only"] = "local_only"
    release: Literal["manual"] = "manual"
    proposal_key: Reference
    branch: Annotated[str, Field(pattern=r"^kora/improvement/[0-9a-f]{64}$")]
    title: str
    proposal: Proposal
