from hashlib import sha256
from typing import Annotated, Literal, Self, TypeAlias

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.ci_eval import Answer
from kora.engine.deterministic_eval import Check
from kora.protocols.agent_node import AgentNodeSpec
from kora.protocols.authentication import Principal
from kora.protocols.boundary import BoundaryModel
from kora.protocols.evaluator import Source as Source
from kora.protocols.identity import Count, Identifier, Sha256

Label: TypeAlias = Literal["supports", "does_not_support", "insufficient_evidence"]
Origin: TypeAlias = Literal["production", "evaluation", "judge", "improvement"]
Blocked: TypeAlias = Literal[
    "unavailable", "insufficient_evidence", "deterministic_failure", "checker_error"
]
Text = Annotated[str, StringConstraints(max_length=512, pattern=r"\S")]


class ReviewModel(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


class Criterion(ReviewModel):
    id: Identifier
    question: Text
    required_sources: Annotated[tuple[Source, ...], Field(min_length=1, max_length=5)]
    impact: Literal["advisory", "human_review"]

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        if len(set(self.required_sources)) != len(self.required_sources):
            raise ValueError("duplicate required source")
        return self


class Rubric(ReviewModel):
    version: Identifier
    owner: Identifier
    criterion: Criterion


class FactRef(ReviewModel):
    run_id: Identifier
    attempt_id: Identifier
    event_id: Identifier
    artifact_digest: Sha256
    line_ref: Annotated[int, Field(gt=0)]

    def __hash__(self) -> int:
        return hash(
            (
                self.run_id,
                self.attempt_id,
                self.event_id,
                self.artifact_digest,
                self.line_ref,
            )
        )


class Fact(ReviewModel):
    confirmed: bool
    ref: FactRef
    source: Source
    excerpt: Annotated[str, StringConstraints(max_length=2048, pattern=r"\S")]


def _check_scope(run_id: str, facts: tuple[Fact, ...]) -> None:
    refs = {fact.ref for fact in facts}
    if len(refs) != len(facts) or any(ref.run_id != run_id for ref in refs):
        raise ValueError("ambiguous or foreign run evidence")


class ReviewAccess(ReviewModel):
    principal: Principal
    namespace_id: Identifier
    run_id: Identifier
    owned_attempts: tuple[Identifier, ...]
    blind_arm: Literal["A", "B"] | None
    judge_allowed: bool
    within_retention: bool

    def permitted(self) -> bool:
        return (
            self.blind_arm is None
            and self.judge_allowed
            and self.within_retention
            and permits(self.principal, self.namespace_id, NamespaceOperation.READ)
            and permits(self.principal, self.namespace_id, NamespaceOperation.RESULT)
        )


class RunEvidence(ReviewModel):
    namespace_id: Identifier
    run_id: Identifier
    status: Literal["succeeded", "failed", "cancelled"]
    origin: Origin
    visibility: Literal["full", "truncated_required_evidence", "expired"]
    facts: Annotated[tuple[Fact, ...], Field(max_length=32)]

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        _check_scope(self.run_id, self.facts)
        return self


def _literal(answer: Answer, facts: tuple[Fact, ...]) -> bool:
    return bool(answer.quote.strip()) and any(
        answer.quote in fact.excerpt for fact in facts if fact.source == "log"
    )


class JudgeRequest(ReviewModel):
    rubric: Rubric
    run_id: Identifier
    status: Literal["succeeded", "failed", "cancelled"]
    answer: Answer | None
    facts: Annotated[tuple[Fact, ...], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def check_request(self) -> Self:
        _check_scope(self.run_id, self.facts)
        if not all(fact.confirmed for fact in self.facts):
            raise ValueError("unconfirmed evidence")
        required = set(self.rubric.criterion.required_sources)
        if {fact.source for fact in self.facts} != required:
            raise ValueError("invalid evidence scope")
        if ("log" in required) != (self.answer is not None) or (
            self.answer is not None and not _literal(self.answer, self.facts)
        ):
            raise ValueError("unverified answer")
        return self

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


def prepare_review(
    access: ReviewAccess,
    evidence: RunEvidence,
    answer: Answer | None,
    rubric: Rubric,
    hard_check: Check,
) -> JudgeRequest | Blocked:
    if (
        not access.permitted()
        or access.namespace_id != evidence.namespace_id
        or access.run_id != evidence.run_id
        or evidence.origin != "production"
        or evidence.visibility == "expired"
        or any(
            fact.ref.attempt_id not in access.owned_attempts for fact in evidence.facts
        )
    ):
        return "unavailable"
    if hard_check == "fail":
        return "deterministic_failure"
    if hard_check == "error":
        return "checker_error"
    required = set(rubric.criterion.required_sources)
    facts = tuple(
        fact for fact in evidence.facts if fact.confirmed and fact.source in required
    )
    if (
        evidence.visibility != "full"
        or hard_check != "pass"
        or ("log" in required and answer is None)
        or {fact.source for fact in facts} != required
    ):
        return "insufficient_evidence"
    if "log" in required and answer is not None and not _literal(answer, facts):
        return "deterministic_failure"
    return JudgeRequest(
        rubric=rubric,
        run_id=evidence.run_id,
        status=evidence.status,
        answer=answer if "log" in required else None,
        facts=facts,
    )


class Citation(ReviewModel):
    ref: FactRef
    quote: Text | None = None


class Verdict(ReviewModel):
    label: Label
    rationale: Text
    citations: Annotated[tuple[Citation, ...], Field(min_length=1, max_length=16)]


class JudgeProfile(ReviewModel):
    model: Identifier
    harness: Identifier
    settings_digest: Sha256
    agent: AgentNodeSpec | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @classmethod
    def bind(cls, agent: AgentNodeSpec) -> Self:
        target = agent.target
        return cls(
            model=target.model,
            harness=target.harness,
            settings_digest=agent.digest,
            agent=agent,
        )

    @model_validator(mode="after")
    def matches_agent(self) -> Self:
        if self.agent is not None and (
            self.agent.digest != self.settings_digest
            or self.agent.target.model != self.model
            or self.agent.target.harness != self.harness
        ):
            raise ValueError("judge profile does not match agent")
        return self


class Recorded(ReviewModel):
    recording_digest: Sha256


class Live(ReviewModel):
    adapter: Identifier
    input_tokens: Count
    output_tokens: Count
    token_limit: Annotated[int, Field(gt=0)]
    cost_microusd: Count | None
    budget_microusd: Count

    @property
    def within_limits(self) -> bool:
        return (
            self.input_tokens + self.output_tokens <= self.token_limit
            and self.cost_microusd is not None
            and self.cost_microusd <= self.budget_microusd
        )


class Judgment(ReviewModel):
    request: JudgeRequest
    request_digest: Sha256
    profile: JudgeProfile
    execution: Recorded | Live
    verdict: Verdict

    @model_validator(mode="after")
    def verify(self) -> Self:
        if self.request_digest != self.request.digest:
            raise ValueError("response does not match request")
        facts = {fact.ref: fact for fact in self.request.facts}
        cited: set[Source] = set()
        for citation in self.verdict.citations:
            fact = facts.get(citation.ref)
            if fact is None or (
                citation.quote is not None and citation.quote not in fact.excerpt
            ):
                raise ValueError("unverified judge citation")
            cited.add(fact.source)
        if self.verdict.label != "insufficient_evidence" and cited != set(
            self.request.rubric.criterion.required_sources
        ):
            raise ValueError("missing required citation")
        return self
