from datetime import UTC
from hashlib import sha256
from typing import Annotated, Literal, cast

from pydantic import MISSING, Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.ir.checked_review import digest, quote_report
from kora.ir.json import JsonObject, JsonObjectField
from kora.ir.node import ErrorClass
from kora.ir.scalars import NodeId
from kora.ir.vcs_ref import VcsRef, checked_projection
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Instant, Sha256

Key = Annotated[StrictStr, Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")]
Step = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
CommitSha = Annotated[StrictStr, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
GateKey = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_.:-]{0,63}$")]
ChannelKey = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
BoundApprovalStatus = Literal[
    "pending", "approved", "rejected", "expired", "invalidated"
]
BoundApprovalFilter = Literal[
    "pending", "approved", "rejected", "expired", "invalidated", "all"
]


class QuoteBinding(BoundaryModel):
    report_id: Key
    receipt_id: Key
    report_digest: Sha256
    receipt_digest: Sha256
    report_contract: Sha256
    receipt_contract: Sha256
    execution_contract: Sha256
    prompt_digest: Sha256


class QuoteFacts(BoundaryModel):
    message: Annotated[StrictStr, Field(min_length=1, max_length=65536, repr=False)]
    matched: StrictBool
    positions: tuple[StrictInt, StrictInt] | tuple[()]
    source: Literal["$params.message"]
    quote: Literal["classify.summary.quote"]
    source_digest: Sha256
    proof: QuoteBinding

    def verify(self, run_id: str, summary_id: str, answer: JsonObject) -> None:
        report = quote_report({"message": self.message}, answer, run_id[4:], summary_id)
        if (
            self.proof.report_id == self.proof.receipt_id
            or self.source_digest != report["source_digest"]
            or self.matched != report["matched"]
            or list(self.positions) != report["positions"]
            or self.proof.report_digest != digest(report)
        ):
            raise ValueError("Mismatched quote evidence")


class InboxItem(BoundaryModel):
    version: Literal[1, 3]
    id: Key
    run_id: Annotated[StrictStr, Field(pattern=r"^run_[0-7][0-9A-HJKMNP-TV-Z]{25}$")]
    graph: Step
    graph_version_id: Annotated[
        StrictStr, Field(pattern=r"^gv_[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    ]
    step: Step
    question: Annotated[StrictStr, Field(min_length=1, max_length=512)]
    deadline: Instant
    agent: Step
    attempt_id: Key
    result_id: Key
    session_id: Key
    result_digest: Sha256
    session_digest: Sha256
    schema_digest: Sha256
    source_digest: Sha256
    graph_digest: Sha256
    cost_digest: Sha256
    proof: QuoteBinding | MISSING = MISSING

    @model_validator(mode="after")
    def require_binding(self) -> "InboxItem":
        if (self.version == 3) != (self.proof is not MISSING) or (
            self.version == 3
            and (self.graph, self.agent, self.step)
            != ("support_topic", "classify", "review")
        ):
            raise ValueError("Incompatible review binding")
        return self

    def revision(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class InboxAnswer(BoundaryModel):
    revision: Sha256
    decision: Literal["approve", "reject"]
    comments: Annotated[StrictStr, Field(max_length=2048, pattern=r"^[^\x00]*$")] = ""


class BoundApprovalError(BoundaryModel):
    error_class: ErrorClass
    reason: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class BoundApprovalItem(BoundaryModel):
    version: Literal[2] = 2
    id: Key
    run_id: Annotated[StrictStr, Field(pattern=r"^run_[0-7][0-9A-HJKMNP-TV-Z]{25}$")]
    graph_version_id: Annotated[
        StrictStr, Field(pattern=r"^gv_[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    ]
    step: NodeId
    channel: ChannelKey
    status: BoundApprovalStatus
    deadline: Instant | None
    context_artifact_version_id: Key | None
    bound_commit_sha: CommitSha
    bound_digests: dict[GateKey, Sha256]
    observed_head_sha: CommitSha | None
    target_ref: VcsRef | None
    form: JsonObjectField
    cost_digest: Sha256 | None
    error: BoundApprovalError | None = None

    def revision(self) -> str:
        preimage = cast(
            JsonObject,
            {
                "version": self.version,
                "id": self.id,
                "run_id": self.run_id,
                "graph_version_id": self.graph_version_id,
                "step": self.step,
                "channel": self.channel,
                "deadline": None
                if self.deadline is None
                else self.deadline.astimezone(UTC).isoformat(),
                "context_artifact_version_id": self.context_artifact_version_id,
                "bound_commit_sha": self.bound_commit_sha,
                "bound_digests": dict(sorted(self.bound_digests.items())),
                "form": self.form,
                "cost_digest": self.cost_digest,
            },
        )
        if self.target_ref is not None:
            preimage["target_ref"] = checked_projection(self.target_ref)
        return sha256(canonical_bytes(preimage)).hexdigest()


class BoundInboxAnswer(BoundaryModel):
    revision: Sha256
    decision: Literal["approve", "reject"]
    comments: Annotated[StrictStr, Field(max_length=2048, pattern=r"^[^\x00]*$")] = ""
