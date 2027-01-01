import asyncio
import re
import socket
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import IPv6Address, ip_address
from typing import Literal, Protocol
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
from kora.observability.settings import MIN_SECRET_LENGTH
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
CI_PHRASES = (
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


class PersonalReply(JudgeReply):
    profile: JudgeProfile


PERSONAL_TIMEOUT = 30
PERSONAL_POST_SECONDS = 12
PERSONAL_REVIEW_SECONDS = 35


class Provider(Protocol):
    @property
    def profile(self) -> JudgeProfile: ...
    async def evaluate(self, request: JudgeRequest) -> JudgeReply: ...


class PersonalProvider(ABC):
    @property
    @abstractmethod
    def profile(self) -> JudgeProfile: ...

    @abstractmethod
    async def evaluate(self, request: JudgeRequest) -> PersonalReply: ...


def judge_timeout(provider: Provider | None) -> int:
    return PERSONAL_TIMEOUT if isinstance(provider, PersonalProvider) else 3


def _public_ip(value: str) -> str:
    address = ip_address(value)
    if (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or isinstance(address, IPv6Address)
        and (
            address.scope_id is not None
            or address.ipv4_mapped is not None
            or address.sixtofour is not None
            or address.is_site_local
        )
    ):
        raise ValueError("non-public judge address")
    return str(address)


def judge_endpoint(value: str) -> httpx.URL:
    if (
        len(value) > 2048
        or not value.startswith("https://")
        or not value.isascii()
        or not value.isprintable()
        or not set(value).isdisjoint("?#\\ ")
    ):
        raise ValueError("invalid judge URL")
    parsed = urlsplit(value)
    host = parsed.hostname
    if (
        not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port == 0
        or parsed.netloc.endswith(":")
        or "%" in host
    ):
        raise ValueError("invalid judge authority")
    try:
        ip_address(host)
    except ValueError:
        domain = host.removesuffix(".")
        if (
            domain == "localhost"
            or domain.endswith(".localhost")
            or len(domain) > 253
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in domain.split(".")
            )
            or re.fullmatch(r"(?:[0-9]+|0x[a-f0-9]+)", domain.split(".")[-1])
        ):
            raise ValueError("invalid judge host") from None
    else:
        _public_ip(host)
    target = httpx.URL(value)
    if target.raw_host.decode("ascii") != host or (target.port or 443) != (
        parsed.port or 443
    ):
        raise ValueError("ambiguous judge authority")
    return target


async def resolve_judge(host: str, port: int) -> tuple[str, ...]:
    records = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return tuple(str(record[4][0]) for record in records)


@dataclass(frozen=True)
class RemoteJudge:
    url: str
    profile: JudgeProfile
    token: str = field(repr=False)
    resolve: Callable[[str, int], Awaitable[tuple[str, ...]]] = resolve_judge
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)
    step_data: Literal["none", "output", "input", "both"] = "none"

    def __post_init__(self) -> None:
        judge_endpoint(self.url)

    async def evaluate(self, request: JudgeRequest) -> JudgeReply:
        payload: dict[str, object] = {
            "model": self.profile.model,
            "request_digest": request.digest,
            "request": request.model_dump(mode="json"),
            "max_output_tokens": 512,
        }
        data = await post_https(
            self.url, self.token, payload, self.resolve, self.transport
        )
        return JudgeReply.model_validate_json(data)


async def post_https(
    url: str,
    token: str,
    payload: dict[str, object],
    resolve: Callable[[str, int], Awaitable[tuple[str, ...]]] = resolve_judge,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 3,
) -> bytes:
    target = judge_endpoint(url)
    host = target.raw_host.decode("ascii")
    addresses = await resolve(host, target.port or 443)
    if not addresses:
        raise OSError("judge host unavailable")
    try:
        approved = tuple(_public_ip(address) for address in addresses)
    except ValueError:
        raise OSError("judge host unavailable") from None
    return await post_json(
        target.copy_with(host=approved[0]),
        payload,
        transport,
        host=host,
        authority=target.netloc.decode("ascii"),
        token=token,
        timeout=timeout,
    )


async def post_json(
    target: httpx.URL,
    payload: dict[str, object],
    transport: httpx.AsyncBaseTransport | None,
    *,
    host: str | None = None,
    authority: str | None = None,
    token: str | None = None,
    timeout: float = 3,
) -> bytes:
    headers = {"Accept-Encoding": "identity"}
    if authority and token:
        headers.update({"Host": authority, "Authorization": "Bearer " + token})
    async with (
        httpx.AsyncClient(
            trust_env=False,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        ) as client,
        client.stream(
            "POST",
            target,
            extensions={"sni_hostname": host} if host else {},
            json=payload,
            headers=headers,
        ) as response,
    ):
        response.raise_for_status()
        media = response.headers.get_list("content-type")
        if (
            len(media) != 1
            or media[0].partition(";")[0].strip().lower() != "application/json"
            or response.headers.get("content-encoding", "identity").strip().lower()
            != "identity"
        ):
            raise ValueError("invalid judge response headers")
        data = bytearray()
        async for chunk in response.aiter_raw():
            if len(data) + len(chunk) > 16384:
                raise ValueError("oversize reply")
            data.extend(chunk)
        if not isinstance(decode_strict_json(data, 16384, 10), dict):
            raise ValueError("invalid reply")
        return bytes(data)


def configured_judge(environment: Mapping[str, str]) -> RemoteJudge | None:
    url = environment.get("KORA_REVIEW_JUDGE_URL", "")
    model = environment.get("KORA_REVIEW_JUDGE_MODEL", "")
    token = environment.get("KORA_REVIEW_JUDGE_TOKEN", "")
    step_data = environment.get("KORA_REVIEW_JUDGE_STEP_DATA", "none")
    if not url and not model and not token and step_data == "none":
        return None
    if (
        step_data not in ("none", "output", "input", "both")
        or not re.fullmatch("[A-Za-z0-9._-]{1,64}", model)
        or len(token) < MIN_SECRET_LENGTH
        or not re.fullmatch(r"[!-~]{1,4096}", token)
    ):
        raise ValueError("incomplete judge configuration")
    try:
        return RemoteJudge(
            url,
            JudgeProfile(
                model=model,
                harness="review_https_v1",
                settings_digest=sha256((url + "|" + model).encode()).hexdigest(),
            ),
            token,
            step_data=step_data,
        )
    except (ValueError, httpx.InvalidURL):
        raise ValueError("incomplete judge configuration") from None


def ci_excerpt(log: str, quote: object) -> str | None:
    if not isinstance(quote, str) or quote not in CI_PHRASES or quote not in log:
        return None
    fragments = sorted((log.index(text), text) for text in CI_PHRASES if text in log)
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
    route_timer: asyncio.Timeout,
) -> Assessment:
    if provider is None or not sample.ci:
        return Assessment.model_validate(
            {
                **assessment.model_dump(),
                "judge": "unavailable",
                "needs_human_review": True,
            }
        )
    run = "unavailable" if result is None else result.run_id
    answer = checked.answer
    excerpt = ci_excerpt(sample.ci.log, answer.quote) if answer else None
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
        return Assessment.model_validate(
            {**assessment.model_dump(), "judge": request, "needs_human_review": True}
        )
    return await evaluate_request(provider, request, assessment, route_timer)


async def evaluate_request(
    provider: Provider,
    request: JudgeRequest,
    assessment: Assessment,
    route_timer: asyncio.Timeout,
) -> Assessment:
    base = Assessment.model_validate(
        {
            **assessment.model_dump(),
            "model": provider.profile.model,
            "profile_digest": provider.profile.settings_digest,
            "request_digest": request.digest,
            "judge": "error",
            "needs_human_review": True,
        }
    )
    try:
        if isinstance(provider, PersonalProvider):
            deadline = route_timer.when()
            if deadline is None or asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            route_timer.reschedule(
                deadline - PERSONAL_POST_SECONDS + PERSONAL_REVIEW_SECONDS
            )
        async with asyncio.timeout(judge_timeout(provider)):
            reply = await provider.evaluate(request)
        profile = (
            reply.profile if isinstance(reply, PersonalReply) else provider.profile
        )
        execution = Live(
            adapter=profile.harness,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            token_limit=32768 if isinstance(provider, PersonalProvider) else 4096,
            cost_microusd=reply.cost_microusd,
            budget_microusd=2**63 - 1,
        )
        base = Assessment.model_validate(
            {
                **base.model_dump(),
                "model": profile.model,
                "profile_digest": profile.settings_digest,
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
            profile=profile,
            execution=execution,
            verdict=reply.verdict,
        )
        label = judgment.verdict.label
        return Assessment.model_validate(
            {
                **base.model_dump(),
                "judge": label,
                "citation": judgment.verdict.citations[0].ref.event_id,
                "reason": "weak_quote"
                if label == "does_not_support" and request.rubric == RUBRIC
                else assessment.reason,
                "needs_human_review": True,
            }
        )
    except (httpx.HTTPError, TimeoutError, OSError):
        return Assessment.model_validate({**base.model_dump(), "judge": "unavailable"})
    except (ValidationError, ValueError):
        return base
