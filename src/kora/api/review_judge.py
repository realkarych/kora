import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from kora.api.review_checks import Checked, Fixture
from kora.engine.judge import (
    Criterion,
    Fact,
    FactRef,
    JudgeProfile,
    JudgeRequest,
    Judgment,
    Live,
    ReviewAccess,
    ReviewModel,
    Rubric,
    RunEvidence,
    Verdict,
    prepare_review,
)
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.run_result import RunResult
from kora.models.run_review import Assessment
from kora.protocols.authentication import Principal
from kora.protocols.identity import Count, Sha256

RUBRIC = Rubric(
    version="ci_quote.v1",
    owner="kora",
    criterion=Criterion(
        id="cause",
        question="Does the quote explain the cause or only a consequence?",
        required_sources=("log",),
        impact="human_review",
    ),
)
PHRASES = (
    "Upload cancelled",
    "Upstream build failed before packaging",
    "Upstream build failed",
    "No artifact to package",
    "Runner lost connection before tests started",
    "Runner lost connection",
    "Setup failed",
    "AssertionError: expected 12, got 10",
    "expected 12, got 10",
    "test_cart_total FAILED",
    "AssertionError",
)


class JudgeReply(ReviewModel):
    request_digest: Sha256
    verdict: Verdict
    input_tokens: Count
    output_tokens: Count
    cost_microusd: Count | None


class Provider(Protocol):
    @property
    def profile(self) -> JudgeProfile: ...
    async def evaluate(self, request: JudgeRequest) -> JudgeReply: ...


@dataclass(frozen=True)
class RemoteJudge:
    url: str
    profile: JudgeProfile
    token: str = field(repr=False)

    async def evaluate(self, request: JudgeRequest) -> JudgeReply:
        payload = {
            "model": self.profile.model,
            "request_digest": request.digest,
            "request": request.model_dump(mode="json"),
            "max_output_tokens": 512,
        }
        async with (
            httpx.AsyncClient(
                trust_env=False, timeout=3, follow_redirects=False
            ) as client,
            client.stream(
                "POST",
                self.url,
                json=payload,
                headers={
                    "Authorization": "Bearer " + self.token,
                    "Accept-Encoding": "identity",
                },
            ) as response,
        ):
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > 16384:
                    raise ValueError("oversize reply")
                data.extend(chunk)
            if not isinstance(decode_strict_json(data, 16384, 10), dict):
                raise ValueError("invalid reply")
            return JudgeReply.model_validate_json(data)


def configured_judge(environment: Mapping[str, str]) -> RemoteJudge | None:
    url = environment.get("KORA_REVIEW_JUDGE_URL", "")
    model = environment.get("KORA_REVIEW_JUDGE_MODEL", "")
    token = environment.get("KORA_REVIEW_JUDGE_TOKEN", "")
    if not url and not model and not token:
        return None
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or not re.fullmatch("[A-Za-z0-9._-]{1,64}", model)
        or not re.fullmatch(r"[!-~]{1,4096}", token)
    ):
        raise ValueError("incomplete judge configuration")
    return RemoteJudge(
        url,
        JudgeProfile(
            model=model,
            harness="review_https_v1",
            settings_digest=sha256((url + "|" + model).encode()).hexdigest(),
        ),
        token,
    )


def _excerpt(log: str, quote: str) -> str | None:
    if quote not in PHRASES:
        return None
    fragments = sorted((log.index(text), text) for text in PHRASES if text in log)
    selected: list[str] = []
    end = 0
    for start, phrase in sorted(fragments, key=lambda pair: (pair[0], -len(pair[1]))):
        if start >= end:
            selected.append(phrase)
            end = start + len(phrase)
    return ". ".join(selected) if selected else None


async def judge(
    provider: Provider | None,
    principal: Principal,
    namespace: str,
    sample: Fixture,
    result: RunResult | None,
    event_id: str | None,
    checked: Checked,
    assessment: Assessment,
) -> Assessment:
    if provider is None or not sample.ci:
        return assessment.model_copy(
            update={"judge": "unavailable", "needs_human_review": True}
        )
    run = "unavailable" if result is None else result.run_id
    answer = checked.answer
    excerpt = _excerpt(sample.ci.log, answer.quote) if answer else None
    facts: tuple[Fact, ...] = ()
    if result and event_id and excerpt and answer and checked.check == "pass":
        facts = (
            Fact(
                confirmed=True,
                source="log",
                excerpt=excerpt,
                ref=FactRef(
                    run_id=run,
                    attempt_id=result.attempt_id,
                    event_id=event_id,
                    artifact_digest=sample.digest,
                    line_ref=1
                    + sample.ci.log[: sample.ci.log.index(answer.quote)].count("\n"),
                ),
            ),
        )
    request = prepare_review(
        ReviewAccess(
            principal=principal,
            namespace_id=namespace,
            run_id=run,
            owned_attempts=(result.attempt_id,) if result and event_id else (),
            blind_arm=None,
            judge_allowed=True,
            within_retention=True,
        ),
        RunEvidence(
            namespace_id=namespace,
            run_id=run,
            status="succeeded" if result else "failed",
            origin="production",
            visibility="full" if facts else "truncated_required_evidence",
            facts=facts,
        ),
        answer,
        RUBRIC,
        checked.check,
    )
    if isinstance(request, str):
        return assessment.model_copy(
            update={"judge": request, "needs_human_review": True}
        )
    base = assessment.model_copy(
        update={
            "model": provider.profile.model,
            "profile_digest": provider.profile.settings_digest,
            "request_digest": request.digest,
            "judge": "error",
            "needs_human_review": True,
        }
    )
    try:
        async with asyncio.timeout(3):
            reply = await provider.evaluate(request)
        execution = Live(
            adapter=provider.profile.harness,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            token_limit=4096,
            cost_microusd=reply.cost_microusd,
            budget_microusd=2**63 - 1,
        )
        base = base.model_copy(
            update={
                "input_tokens": reply.input_tokens,
                "output_tokens": reply.output_tokens,
                "judge_microusd": reply.cost_microusd,
            }
        )
        if (
            execution.input_tokens + execution.output_tokens > execution.token_limit
            or execution.output_tokens > 512
        ):
            return base
        judgment = Judgment(
            request=request,
            request_digest=reply.request_digest,
            profile=provider.profile,
            execution=execution,
            verdict=reply.verdict,
        )
        label = judgment.verdict.label
        return base.model_copy(
            update={
                "judge": label,
                "citation": judgment.verdict.citations[0].ref.event_id,
                "reason": "weak_quote"
                if label == "does_not_support"
                else checked.reason,
                "needs_human_review": True,
            }
        )
    except (httpx.HTTPError, TimeoutError, OSError):
        return base.model_copy(update={"judge": "unavailable"})
    except (ValidationError, ValueError):
        return base
