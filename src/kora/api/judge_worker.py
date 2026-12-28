import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from kora.api.review_judge import judge_endpoint, post_https, post_json, resolve_judge
from kora.engine.agent_node_config import (
    AgentRefused,
    JudgePolicy,
    authorize_judge,
)
from kora.engine.judge import JudgeProfile, JudgeRequest, Judgment, Live, Rubric
from kora.engine.judge_dispatch import validate_reply
from kora.engine.judge_runtime import Inventory, Submission, WorkerReply
from kora.ir.vcs_ref_json import decode_strict_json
from kora.observability.settings import MIN_SECRET_LENGTH
from kora.protocols.agent_node import (
    AgentJob,
    AgentNodeSpec,
    AgentRecord,
)
from kora.protocols.identity import Identifier


class JudgePeer(Protocol):
    async def post(self, payload: dict[str, object], timeout: float = 3) -> bytes: ...


@dataclass(frozen=True)
class TeamJudgePeer:
    url: str
    token: str = field(repr=False)
    resolve: Callable[[str, int], Awaitable[tuple[str, ...]]] = resolve_judge
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    async def post(self, payload: dict[str, object], timeout: float = 3) -> bytes:
        return await post_https(
            self.url, self.token, payload, self.resolve, self.transport, timeout=timeout
        )


@dataclass(frozen=True)
class PersonalJudgePeer:
    socket: str

    async def post(self, payload: dict[str, object], timeout: float = 3) -> bytes:
        return await post_json(
            httpx.URL("http://localhost/judge"),
            payload,
            httpx.AsyncHTTPTransport(uds=self.socket, trust_env=False),
            timeout=timeout,
        )


@dataclass(frozen=True)
class JudgeInstallation:
    policies: Mapping[str, JudgePolicy]
    peer: JudgePeer

    def policy(self, namespace: str) -> JudgePolicy:
        return self.policies.get(namespace, JudgePolicy())

    async def preflight(
        self, namespace: str, spec: AgentNodeSpec, rubric: Rubric
    ) -> AgentJob:
        policy = self.policy(namespace)
        sources = rubric.criterion.required_sources
        authorize_judge(spec, policy, sources)
        timeout = 2
        async with asyncio.timeout(timeout):
            data = await self.peer.post(
                {
                    "operation": "inventory",
                    "namespace_id": namespace,
                    "target": spec.target.model_dump(mode="json"),
                },
                timeout=timeout,
            )
        try:
            inventory = Inventory.model_validate_json(data)
        except ValueError:
            raise AgentRefused("invalid judge inventory") from None
        return inventory.select(spec, policy, sources)

    async def submit(
        self, namespace: str, job: AgentJob, request: JudgeRequest, delivery_id: str
    ) -> Judgment:
        if job.origin != "judge":
            raise ValueError("judge job required")
        timeout = min(job.spec.limits.seconds, 10)
        async with asyncio.timeout(timeout):
            task = Submission(
                operation="submit",
                namespace_id=namespace,
                job=job,
                settings_digest=job.spec.digest,
                request=request,
                request_digest=request.digest,
                delivery_id=delivery_id,
            )
            data = await self.peer.post(task.model_dump(mode="json"), timeout=timeout)
        result = WorkerReply.model_validate_json(data)
        if (
            result.delivery_id != delivery_id
            or result.worker_id != job.worker_id
            or result.target != job.spec.target
            or not isinstance(result.reply.execution, Live)
        ):
            raise ValueError("judge worker mismatch")
        return validate_reply(job, JudgeProfile.bind(job.spec), request, result.reply)


class InstallationConfig(AgentRecord):
    policies: dict[Identifier, JudgePolicy]
    url: str | None = None
    socket: str | None = None


def configured_installation(
    environment: Mapping[str, str], *, personal: bool = False
) -> JudgeInstallation | None:
    raw = environment.get("KORA_JUDGE_CONFIG")
    token = environment.get("KORA_JUDGE_TOKEN")
    if raw is None and token is None:
        return None
    try:
        if raw is None or not isinstance(
            decode_strict_json(raw.encode(), 65536, 10), dict
        ):
            raise ValueError
        if environment.get("KORA_PERSONAL_JUDGE", "0") != "0" or environment.get(
            "KORA_REVIEW_JUDGE_URL"
        ):
            raise ValueError
        settings = InstallationConfig.model_validate_json(raw)
        peer: JudgePeer
        if personal:
            if (
                settings.url is not None
                or token is not None
                or not settings.socket
                or not settings.socket.startswith("/")
                or not settings.socket.isprintable()
            ):
                raise ValueError
            peer = PersonalJudgePeer(settings.socket)
        else:
            if (
                settings.socket is not None
                or not settings.url
                or token is None
                or len(token) < MIN_SECRET_LENGTH
                or not re.fullmatch(r"[!-~]{1,4096}", token)
            ):
                raise ValueError
            judge_endpoint(settings.url)
            peer = TeamJudgePeer(settings.url, token)
        return JudgeInstallation(settings.policies, peer)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("invalid judge installation") from None
