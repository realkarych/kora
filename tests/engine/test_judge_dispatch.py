from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256

import pytest

from kora.engine.agent_node_config import (
    AgentNodeSpec,
    AgentRefused,
    WorkerProfile,
    preflight_agent,
)
from kora.engine.ci_eval import CI_DECISION, Answer, CiObservation, CiSample
from kora.engine.deterministic_eval import Check
from kora.engine.judge import (
    Blocked,
    Citation,
    JudgeProfile,
    JudgeRequest,
    Judgment,
    Live,
    Recorded,
    Verdict,
)
from kora.engine.judge_calibration import assess
from kora.engine.judge_dispatch import (
    JudgeDispatch,
    JudgeReply,
    ReviewInput,
    ReviewLedger,
)
from kora.ir.config import AgentConfig
from kora.protocols.agent_node import AgentBudget, AgentJob
from tests.engine.test_agent_node_config import (
    DISCOVERY,
    LIMITS,
    POLICY,
    REVIEWER,
    SERVER,
    SKILL,
    SPEC,
)
from tests.engine.test_judge import CAUSE, LOG, PROFILE, RUBRIC, access, evidence

BOUND = JudgeProfile.bind(SPEC)
INPUT = ReviewInput(access(), evidence(), CAUSE, "pass")


def recorded_reply(job: AgentJob, payload: str, delivery_id: str) -> str:
    packet = JudgeRequest.model_validate_json(payload)
    budget = AgentBudget(job.spec)
    assert job.origin == "judge"
    assert job.worker_id == "review"
    assert job.spec.agent.harness == "claude"
    assert job.spec.agent.model == "claude-sonnet-5-5"
    assert job.spec.agent.system_prompt_append == "Use confirmed facts"
    assert job.spec.skills == (SKILL,)
    assert job.spec.mcp_servers == (SERVER,)
    assert len(delivery_id) == 64
    with budget.step(1000) as parent, budget.step(256, subagent="log_checker") as child:
        fact = packet.facts[0]
        assert fact.excerpt == LOG
        assert child.tools == ("Read",)
        assert not child.mcp_servers
        assert parent.mcp_servers == (SERVER,)
        verdict = Verdict(
            label="supports",
            rationale="Upstream failure preceded packaging.",
            citations=(Citation(ref=fact.ref, quote=CAUSE.quote),),
        )
    return JudgeReply(
        request_digest=packet.digest,
        settings_digest=job.spec.digest,
        execution=Recorded(
            recording_digest=sha256(verdict.model_dump_json().encode()).hexdigest()
        ),
        verdict=verdict,
    ).model_dump_json()


def review(
    dispatcher: JudgeDispatch,
    submit: Callable[[AgentJob, str, str], str] = recorded_reply,
    current: ReviewInput = INPUT,
    profile: JudgeProfile = BOUND,
) -> Judgment | Blocked:
    return dispatcher.review(
        key="delivery",
        rubric=RUBRIC,
        profile=profile,
        read=lambda: current,
        submit=submit,
    )


def test_codex_then_claude_with_separate_rights_and_one_paid_delivery() -> None:
    agent = AgentConfig.model_validate(
        {
            "harness": "codex",
            "model": "gpt-5.x",
            "prompt": "Diagnose this build",
            "workspace": {"repo": "checkout", "rev": "a" * 40},
            "sandbox": "workspace_write",
            "permission_mode": "accept_edits",
            "tool_policy": {"allow": ["Write"]},
        }
    )
    executor = AgentNodeSpec.freeze(agent, provider="openai", limits=LIMITS)
    worker = WorkerProfile(
        worker_id="execution",
        target=executor.target,
        limits=LIMITS,
        sandbox="workspace_write",
        permission_mode="accept_edits",
        repositories=("checkout",),
        tools=("Write",),
    )
    workers = (worker, REVIEWER)
    dispatcher = JudgeDispatch(DISCOVERY, workers, POLICY, ReviewLedger())
    calls: list[AgentJob] = []
    deliveries: list[str] = []

    def submit(job: AgentJob, payload: str, delivery_id: str) -> str:
        calls.append(job)
        if job.origin == "production":
            assert job.worker_id == "execution"
            assert job.spec == executor
            assert payload == LOG
            return CAUSE.model_dump_json()
        deliveries.append(delivery_id)
        return recorded_reply(job, payload, delivery_id)

    job = preflight_agent(executor, DISCOVERY, workers)
    answer = Answer.model_validate_json(submit(job, LOG, "production"))
    check = CI_DECISION.evaluate(
        CiSample(CiObservation(job="build", log=LOG), answer, "get_upstream_log")
    )
    current = ReviewInput(access(), evidence(), answer, check)
    first = review(dispatcher, submit, current)
    second = review(dispatcher, submit, current)

    assert isinstance(first, Judgment)
    assert first == second
    assert [call.origin for call in calls] == ["production", "judge"]
    assert len(deliveries) == 1
    assert first.profile == BOUND
    assert first.verdict.label == "supports"
    assert assess(check, first.request, first, None) == "uncalibrated"


@pytest.mark.parametrize("check", ["fail", "error"])
@pytest.mark.parametrize("reason", ["expired", "foreign", "blind", "transcripts"])
def test_unavailable_before_checker_outcome(check: Check, reason: str) -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    denied = {
        "expired": replace(
            INPUT, evidence=evidence().model_copy(update={"visibility": "expired"})
        ),
        "foreign": replace(INPUT, access=access("foreign")),
        "blind": replace(INPUT, access=access().model_copy(update={"blind_arm": "A"})),
        "transcripts": replace(INPUT, access=access(transcripts=False)),
    }[reason]
    current = replace(denied, hard_check=check)

    outcome = review(dispatcher, never_submit, current)

    assert isinstance(outcome, str)
    assert outcome == "unavailable"
    assert assess(check, outcome, None, None) == "unavailable"


def never_submit(job: AgentJob, payload: str, delivery_id: str) -> str:
    pytest.fail("forbidden submission")


@pytest.mark.parametrize("origin", ["evaluation", "judge", "improvement"])
def test_no_recursive_judge_dispatch(origin: str) -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    run = evidence().model_copy(update={"origin": origin})

    outcome = review(dispatcher, never_submit, replace(INPUT, evidence=run))

    assert outcome == "unavailable"


@pytest.mark.parametrize(
    ("check", "blocked"),
    [
        ("fail", "deterministic_failure"),
        ("error", "checker_error"),
        ("incomplete", "insufficient_evidence"),
    ],
)
def test_checks_block_new_and_cached_reviews(check: Check, blocked: Blocked) -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    denied = replace(INPUT, hard_check=check)

    initial = review(dispatcher, never_submit, denied)
    accepted = review(dispatcher)
    repeated = review(dispatcher, never_submit, denied)

    assert isinstance(accepted, Judgment)
    assert initial == repeated == blocked


def test_revoked_access_before_return_or_replay_hides_result() -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    expired = replace(
        INPUT, access=access().model_copy(update={"within_retention": False})
    )
    readings = iter((INPUT, expired))

    after = dispatcher.review(
        key="delivery",
        rubric=RUBRIC,
        profile=BOUND,
        read=lambda: next(readings),
        submit=recorded_reply,
    )
    replay = review(dispatcher, never_submit)

    assert after == replay == "unavailable"


def test_inflight_uncertain_and_changed_request_never_resubmit() -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    in_flight: list[Judgment | Blocked] = []

    def timeout(job: AgentJob, payload: str, delivery_id: str) -> str:
        in_flight.append(review(dispatcher, never_submit))
        raise TimeoutError

    with pytest.raises(TimeoutError):
        review(dispatcher, timeout)
    retried = review(dispatcher, never_submit)

    assert in_flight == ["unavailable"]
    assert retried == "unavailable"


def test_changed_evidence_cannot_reuse_a_judgment() -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    changed = replace(INPUT, evidence=evidence(log=LOG + " More lines."))

    accepted = review(dispatcher)
    replay = review(dispatcher, never_submit, changed)
    revoked = review(
        dispatcher, never_submit, replace(INPUT, access=access(transcripts=False))
    )

    assert isinstance(accepted, Judgment)
    assert replay == revoked == "unavailable"


def test_legacy_profile_can_be_read_but_cannot_dispatch() -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    legacy = JudgeProfile.model_validate_json(PROFILE.model_dump_json())

    with pytest.raises(AgentRefused, match="agent required"):
        review(dispatcher, never_submit, profile=legacy)

    assert set(legacy.model_dump()) == {"harness", "model", "settings_digest"}


def test_mismatched_settings_or_unavailable_worker_fail_before_any_retry() -> None:
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    unavailable = JudgeDispatch(DISCOVERY, (), POLICY, ReviewLedger())

    def wrong(job: AgentJob, payload: str, delivery_id: str) -> str:
        reply = JudgeReply.model_validate_json(
            recorded_reply(job, payload, delivery_id)
        )
        return reply.model_copy(update={"settings_digest": "a" * 64}).model_dump_json()

    with pytest.raises(AgentRefused, match="model"):
        review(unavailable, never_submit)
    with pytest.raises(ValueError, match="settings mismatch"):
        review(dispatcher, wrong)
    after = review(dispatcher, never_submit)

    assert after == "unavailable"


def test_shared_reservation_survives_dispatch_change_and_fails_closed_at_capacity() -> (
    None
):
    ledger = ReviewLedger(capacity=1)
    first = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ledger)
    second = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ledger)
    other = ReviewInput(access("other"), evidence("other"), CAUSE, "pass")

    result = review(first)
    full = review(second, never_submit, other)
    replay = review(second, never_submit)

    assert isinstance(result, Judgment)
    assert replay == result
    assert full == "unavailable"


def test_delivery_key_stays_stable_and_usage_cannot_expand_budget() -> None:
    deliveries: list[str] = []
    dispatcher = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())
    restored = JudgeDispatch(DISCOVERY, (REVIEWER,), POLICY, ReviewLedger())

    def over_budget(job: AgentJob, payload: str, delivery_id: str) -> str:
        deliveries.append(delivery_id)
        usage = Live(
            adapter="fixture",
            input_tokens=LIMITS.tokens,
            output_tokens=1,
            token_limit=LIMITS.tokens + 1,
            cost_microusd=1,
            budget_microusd=2,
        )
        reply = JudgeReply.model_validate_json(
            recorded_reply(job, payload, delivery_id)
        )
        return reply.model_copy(update={"execution": usage}).model_dump_json()

    with pytest.raises(ValueError, match="token limit"):
        review(dispatcher, over_budget)
    repeated = review(dispatcher, never_submit)
    with pytest.raises(ValueError, match="token limit"):
        review(restored, over_budget)

    assert repeated == "unavailable"
    assert deliveries[0] == deliveries[1]
