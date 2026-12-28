from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from typing import Literal

from kora.engine.agent_node_config import (
    AgentRefused,
    JudgePolicy,
    WorkerProfile,
    preflight_agent,
)
from kora.engine.ci_eval import Answer
from kora.engine.deterministic_eval import Check
from kora.engine.judge import (
    Blocked,
    JudgeProfile,
    JudgeRequest,
    Judgment,
    Live,
    Recorded,
    ReviewAccess,
    ReviewModel,
    Rubric,
    RunEvidence,
    Verdict,
    prepare_review,
)
from kora.protocols.agent_node import AgentJob
from kora.protocols.identity import Identifier, Sha256
from kora.protocols.loading import Discovery


class JudgeReply(ReviewModel):
    request_digest: Sha256
    settings_digest: Sha256
    execution: Recorded | Live
    verdict: Verdict


class ReviewKey(ReviewModel):
    namespace_id: Identifier
    run_id: Identifier
    rubric_version: Identifier
    profile_digest: Sha256
    key: Identifier

    @property
    def delivery_id(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


@dataclass(frozen=True)
class ReviewInput:
    access: ReviewAccess
    evidence: RunEvidence
    answer: Answer | None
    hard_check: Check

    def prepare(self, rubric: Rubric) -> JudgeRequest | Blocked:
        return prepare_review(
            self.access, self.evidence, self.answer, rubric, self.hard_check
        )


class ReviewLedger:
    def __init__(self, capacity: int = 1024) -> None:
        self._capacity = capacity
        self._reservations: dict[ReviewKey, JudgeReply | None] = {}
        self._lock = Lock()

    def reserve(
        self, identity: ReviewKey
    ) -> JudgeReply | Literal["reserved", "unavailable"]:
        with self._lock:
            if identity in self._reservations:
                return self._reservations[identity] or "unavailable"
            if len(self._reservations) >= self._capacity:
                return "unavailable"
            self._reservations[identity] = None
            return "reserved"

    def complete(self, identity: ReviewKey, reply: JudgeReply) -> None:
        with self._lock:
            if (
                identity not in self._reservations
                or self._reservations[identity] is not None
            ):
                raise ValueError("missing judge reservation")
            self._reservations[identity] = reply


def validate_reply(
    job: AgentJob, profile: JudgeProfile, request: JudgeRequest, reply: JudgeReply
) -> Judgment:
    if reply.settings_digest != profile.settings_digest:
        raise ValueError("judge settings mismatch")
    usage = reply.execution
    if isinstance(usage, Live) and (
        usage.input_tokens + usage.output_tokens > job.spec.limits.tokens
        or usage.token_limit > job.spec.limits.tokens
    ):
        raise ValueError("judge token limit exceeded")
    return Judgment(
        request=request,
        request_digest=reply.request_digest,
        profile=profile,
        execution=usage,
        verdict=reply.verdict,
    )


class JudgeDispatch:
    def __init__(
        self,
        discovery: Discovery,
        workers: tuple[WorkerProfile, ...],
        policy: JudgePolicy,
        ledger: ReviewLedger,
    ) -> None:
        self._discovery = discovery
        self._workers = workers
        self._policy = JudgePolicy.model_validate(policy)
        self._ledger = ledger

    def review(
        self,
        *,
        key: str,
        rubric: Rubric,
        profile: JudgeProfile,
        read: Callable[[], ReviewInput],
        submit: Callable[[AgentJob, str, str], str],
    ) -> Judgment | Blocked:
        current = read()
        request = current.prepare(rubric)
        if isinstance(request, str):
            return request
        profile = JudgeProfile.model_validate(profile)
        if profile.agent is None:
            raise AgentRefused("judge agent required")
        job = preflight_agent(
            profile.agent,
            self._discovery,
            self._workers,
            judge_policy=self._policy,
            sources=rubric.criterion.required_sources,
        )
        identity = ReviewKey(
            namespace_id=current.access.namespace_id,
            run_id=request.run_id,
            rubric_version=rubric.version,
            profile_digest=profile.settings_digest,
            key=key,
        )
        reservation = self._ledger.reserve(identity)
        if reservation == "unavailable":
            return "unavailable"
        if isinstance(reservation, JudgeReply):
            if reservation.request_digest != request.digest:
                return "unavailable"
            reply = reservation
        else:
            delivery_id = identity.delivery_id
            reply = JudgeReply.model_validate_json(
                submit(job, request.model_dump_json(), delivery_id)
            )
        result = validate_reply(job, profile, request, reply)
        latest = read()
        if (
            latest.access.namespace_id != identity.namespace_id
            or latest.prepare(rubric) != request
        ):
            return "unavailable"
        if reservation == "reserved":
            self._ledger.complete(identity, reply)
        return result
