from hashlib import sha256
from typing import TYPE_CHECKING

import httpx
from pydantic import ValidationError

from kora.api.judge_evidence import JudgeUnavailable, recording
from kora.api.judge_inputs import step_inputs
from kora.api.judge_settings import SettingsConflict, destination, preference
from kora.api.review_checks import evidence_digest, fixture, verify_example
from kora.api.review_contract import review_source
from kora.api.review_judge import evaluate_request
from kora.api.run_result_route import ResultIdentityMismatch, RunResultUnavailable
from kora.db import run_reviews as store
from kora.engine.agent_node_config import AgentRefused
from kora.engine.judge import (
    Blocked,
    Criterion,
    Fact,
    FactRef,
    JudgeRequest,
    Live,
    ReviewAccess,
    Rubric,
    RunEvidence,
    Source,
    prepare_review,
)
from kora.ir.json import JsonObject
from kora.ir.review import ReviewRule
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.judge import JudgeSettings
from kora.models.run_review import Assess, Assessment, Judgment

if TYPE_CHECKING:
    from kora.api.run_review import Access, Action


def _status(assessment: Assessment, status: Judgment) -> Assessment:
    return Assessment.model_validate({**assessment.model_dump(), "judge": status})


async def _request(
    access: "Access", settings: JudgeSettings, operation: Assess, assessment: Assessment
) -> tuple[ReviewRule, JudgeRequest | Blocked]:
    sample, result, event = await recording(access)
    rule = sample.review
    if (
        not rule
        or rule.digest != assessment.checker
        or sample.params is None
        or not settings.criterion
        or not event
        or result is None
        or result.attempt_id != assessment.attempt_id
        or result.node_path != settings.step
        or evidence_digest(sample, result, operation.expected) != assessment.evidence
    ):
        raise JudgeUnavailable
    selected: list[tuple[Source, JsonObject]] = []
    if settings.include_output:
        selected.append(("step_output", {"output": result.output}))
    if settings.include_input:
        inputs = await step_inputs(access, rule, result, sample.params)
        if not inputs:
            raise JudgeUnavailable
        selected.append(("step_input", {"inputs": inputs}))
    facts: list[Fact] = []
    for source, data in selected:
        encoded = canonical_bytes(data)
        if len(encoded) > 2048:
            return rule, "insufficient_evidence"
        facts.append(
            Fact(
                confirmed=True,
                source=source,
                excerpt=encoded.decode(),
                ref=FactRef(
                    run_id=result.run_id,
                    attempt_id=result.attempt_id,
                    event_id=event,
                    artifact_digest=sha256(encoded).hexdigest(),
                    line_ref=1,
                ),
            )
        )
    rubric = Rubric(
        version=assessment.rubric,
        owner="kora",
        criterion=Criterion(
            id="step_review",
            question=settings.criterion,
            required_sources=tuple(fact.source for fact in facts),
            impact="human_review",
        ),
    )
    return rule, prepare_review(
        ReviewAccess(
            principal=access.principal,
            namespace_id=access.namespace,
            run_id=result.run_id,
            owned_attempts=(result.attempt_id,),
            blind_arm=None,
            judge_allowed=access.operator,
            within_retention=access.selected.eligible(access.now),
        ),
        RunEvidence(
            namespace_id=access.namespace,
            run_id=result.run_id,
            status="succeeded",
            origin="production",
            visibility="full",
            facts=tuple(facts),
        ),
        None,
        rubric,
        assessment.check,
    )


async def _current(
    action: "Action",
    source: store.ReviewSource,
    rule: ReviewRule,
    settings: JudgeSettings,
    operation: Assess,
) -> None:
    access = action.access
    entry = action.entry
    await access.current()
    async with access.routes.results.database.read_snapshot(
        deadline=access.deadline
    ) as reader:
        saved = await store.entries(
            reader, access.selected.id, access.now, key=entry.key
        )
        if (
            not saved
            or saved[0].digest != action.digest
            or saved[0].document != entry.model_dump_json()
            or saved[0].expires_at != entry.expires_at
        ):
            raise JudgeUnavailable
        if source != access.selected:
            if (
                not operation.example
                or await review_source(reader, access.namespace, source.id) != source
                or not source.eligible(access.now)
            ):
                raise JudgeUnavailable
            verify_example(
                source,
                await fixture(reader, access.namespace, source),
                operation.example,
            )
        if (
            await review_source(reader, access.namespace, access.selected.id)
            != access.selected
            or (await preference(reader, access, rule)).settings != settings
            or not access.selected.eligible(access.now)
            or (entry.expires_at and entry.expires_at <= access.now)
        ):
            raise JudgeUnavailable


async def judge_step(
    action: "Action",
    source: store.ReviewSource,
    settings: JudgeSettings,
    operation: Assess,
    assessment: Assessment,
) -> Assessment:
    access = action.access
    if assessment.check != "pass":
        return _status(
            assessment,
            "deterministic_failure"
            if assessment.check == "fail"
            else "checker_error"
            if assessment.check == "error"
            else "insufficient_evidence",
        )
    target = destination(access)
    if target is None:
        return assessment
    try:
        rule, request = await _request(access, settings, operation, assessment)
        if isinstance(request, str):
            return _status(assessment, request)
        if target.spec is None:
            provider = access.routes.provider
            if provider is None:
                return assessment
            await _current(action, source, rule, settings, operation)
            verdict = await evaluate_request(
                provider, request, assessment, access.timer
            )
        else:
            installation = access.routes.installation
            if installation is None:
                return assessment
            job = await installation.preflight(
                access.namespace, target.spec, request.rubric
            )
            if await _request(access, settings, operation, assessment) != (
                rule,
                request,
            ):
                return assessment
            await _current(action, source, rule, settings, operation)
            delivery = sha256(
                (
                    "step-review:" + request.run_id + settings.revision + action.digest
                ).encode()
            ).hexdigest()
            judged = await installation.submit(access.namespace, job, request, delivery)
            execution = judged.execution
            if not isinstance(execution, Live):
                return assessment
            verdict = Assessment.model_validate(
                {
                    **assessment.model_dump(),
                    "model": judged.profile.model,
                    "profile_digest": judged.profile.settings_digest,
                    "request_digest": request.digest,
                    "input_tokens": execution.input_tokens,
                    "output_tokens": execution.output_tokens,
                    "judge_microusd": execution.cost_microusd,
                    "judge": judged.verdict.label
                    if execution.within_limits
                    else "error",
                    "citation": judged.verdict.citations[0].ref.event_id,
                }
            )
        if await _request(access, settings, operation, assessment) != (rule, request):
            return assessment
        await _current(action, source, rule, settings, operation)
        return verdict
    except (
        JudgeUnavailable,
        RunResultUnavailable,
        ResultIdentityMismatch,
        SettingsConflict,
        AgentRefused,
        OSError,
        TimeoutError,
        httpx.HTTPError,
    ):
        return assessment
    except (ValidationError, ValueError):
        return _status(assessment, "error")
