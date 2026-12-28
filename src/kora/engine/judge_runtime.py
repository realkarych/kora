import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import MISSING

from kora.engine.agent_node_config import (
    AgentRefused,
    JudgePolicy,
    WorkerProfile,
    preflight_agent,
)
from kora.engine.judge import JudgeRequest, Live, Verdict
from kora.engine.judge_dispatch import JudgeReply
from kora.ir.config import AgentConfig, SubagentConfig
from kora.ir.json import JsonObjectField
from kora.protocols.agent_node import (
    AgentBudget,
    AgentJob,
    AgentNodeSpec,
    AgentRecord,
    AgentTarget,
    McpPin,
    Name,
    SkillPin,
    StepGrant,
)
from kora.protocols.evaluator import Source
from kora.protocols.identity import Count, Identifier, Sha256


class Inventory(AgentRecord):
    registered_harnesses: tuple[Name, ...]
    workers: tuple[WorkerProfile, ...]
    manifests: dict[Name, JsonObjectField]

    def select(
        self, spec: AgentNodeSpec, policy: JudgePolicy, sources: tuple[Source, ...]
    ) -> AgentJob:
        job = preflight_agent(
            spec,
            self.registered_harnesses,
            self.workers,
            judge_policy=policy,
            sources=sources,
        )
        for pin in spec.mcp_servers:
            try:
                observed = McpPin.observed(
                    name=pin.name,
                    transport=pin.transport,
                    digest=pin.digest,
                    tools_list=self.manifests.get(pin.name),
                    read_only_tools=pin.tools,
                )
            except ValueError:
                raise AgentRefused("invalid MCP manifest") from None
            if observed != pin:
                raise AgentRefused("MCP manifest changed")
        return job


class Submission(AgentRecord):
    operation: Literal["submit"]
    namespace_id: Identifier
    delivery_id: Sha256
    job: AgentJob
    settings_digest: Sha256
    request: JudgeRequest
    request_digest: Sha256


class WorkerReply(AgentRecord):
    delivery_id: Sha256
    worker_id: Identifier
    target: AgentTarget
    origin: Literal["judge"]
    reply: JudgeReply


@dataclass(frozen=True)
class JudgeTurn:
    delivery_id: str
    target: AgentTarget
    request: JudgeRequest
    grant: StepGrant
    config: AgentConfig | SubagentConfig
    skills: tuple[bytes, ...]
    observations: tuple[tuple[str, Verdict], ...]


class TurnResult(AgentRecord):
    target: AgentTarget
    verdict: Verdict
    input_tokens: Count
    output_tokens: Count
    cost_microusd: Count | None


@dataclass(frozen=True)
class JudgeRuntime:
    inventory: Callable[[], Inventory]
    skills: Mapping[str, bytes]
    harnesses: Mapping[AgentTarget, Callable[[JudgeTurn], Awaitable[TurnResult]]]
    policy: JudgePolicy
    namespace: str
    adapter: str

    async def execute(self, task: Submission) -> WorkerReply:
        spec = task.job.spec
        target = spec.target
        request = task.request
        if (
            task.namespace_id != self.namespace
            or task.settings_digest != spec.digest
            or task.request_digest != request.digest
        ):
            raise AgentRefused("judge submission mismatch")
        sources = request.rubric.criterion.required_sources
        if task.job != self.inventory().select(spec, self.policy, sources):
            raise AgentRefused("judge worker changed")
        harness = self.harnesses.get(target)
        if harness is None:
            raise AgentRefused("judge harness unavailable")
        skills: list[bytes] = []
        for pin in spec.skills:
            content = self.skills.get(pin.name)
            if content is None or SkillPin.observed(pin.name, content) != pin:
                raise AgentRefused("skill content changed")
            skills.append(content)
        budget = AgentBudget(spec)
        agent = spec.agent
        helpers = () if agent.subagents is MISSING else agent.subagents
        share = spec.limits.tokens // (1 + len(helpers))
        observations: list[tuple[str, Verdict]] = []
        turns: list[TurnResult] = []
        for config in (*helpers, agent):
            helper = config.name if isinstance(config, SubagentConfig) else None
            if (
                helpers
                and not helper
                and spec.mcp_servers
                and task.job != self.inventory().select(spec, self.policy, sources)
            ):
                raise AgentRefused("judge worker changed")
            tokens = share if helper else spec.limits.tokens - share * len(helpers)
            with budget.step(tokens, subagent=helper) as grant:
                turn = JudgeTurn(
                    task.delivery_id,
                    target,
                    request,
                    grant,
                    config,
                    () if helper else tuple(skills),
                    () if helper else tuple(observations),
                )
                async with asyncio.timeout(grant.timeout_seconds):
                    result = TurnResult.model_validate(await harness(turn))
                if (
                    result.target != target
                    or result.input_tokens + result.output_tokens > tokens
                ):
                    raise AgentRefused("judge turn mismatch")
                result.verdict.check_citations(request)
                if helper:
                    observations.append((helper, result.verdict))
                turns.append(result)
        costs = [turn.cost_microusd for turn in turns if turn.cost_microusd is not None]
        usage = Live(
            adapter=self.adapter,
            input_tokens=sum(turn.input_tokens for turn in turns),
            output_tokens=sum(turn.output_tokens for turn in turns),
            token_limit=spec.limits.tokens,
            cost_microusd=sum(costs) if len(costs) == len(turns) else None,
            budget_microusd=2**63 - 1,
        )
        return WorkerReply(
            delivery_id=task.delivery_id,
            worker_id=task.job.worker_id,
            target=target,
            origin="judge",
            reply=JudgeReply(
                request_digest=request.digest,
                settings_digest=spec.digest,
                execution=usage,
                verdict=turns[-1].verdict,
            ),
        )
