from typing import Annotated, Literal, Self

from pydantic import MISSING, Field, model_validator

from kora.ir.agent_workspace import commit_id, project_name
from kora.ir.config import AgentConfig, Workspace
from kora.ir.tool_patterns import tool_policy_refusals
from kora.protocols.agent_node import (
    AgentJob,
    AgentLimits,
    AgentRecord,
    AgentTarget,
    McpPin,
    Name,
    SkillPin,
)
from kora.protocols.agent_node import AgentNodeSpec as AgentNodeSpec
from kora.protocols.identity import Identifier
from kora.protocols.judge import Source
from kora.protocols.loading import Discovery
from kora.protocols.metadata import ProtocolName

READ_TOOLS = frozenset({"Read", "Grep", "Glob"})
BASE_FIELDS = frozenset(
    {
        "harness",
        "model",
        "prompt",
        "workspace",
        "sandbox",
        "permission_mode",
        "tool_policy",
        "network_policy",
        "skills",
        "mcp_servers",
        "mcp",
        "trust_repo_config",
        "subagents",
    }
)


class AgentRefused(ValueError):
    pass


class WorkerProfile(AgentRecord):
    worker_id: Identifier
    target: AgentTarget
    limits: AgentLimits
    sandbox: Literal["read_only", "workspace_write", "full_access"]
    permission_mode: Literal["plan", "accept_edits", "dont_ask", "bypass"]
    egress: tuple[Identifier, ...] = ()
    tools: tuple[Name, ...] = ()
    skills: tuple[SkillPin, ...] = ()
    read_only_mcp: tuple[McpPin, ...] = ()
    max_subagents: Annotated[int, Field(ge=0, le=16)] = 0
    optional_fields: tuple[Name, ...] = ()
    repositories: tuple[Name, ...] = ()

    @model_validator(mode="after")
    def check_inventory(self) -> Self:
        if len({pin.name for pin in self.read_only_mcp}) != len(self.read_only_mcp):
            raise ValueError("ambiguous MCP binding")
        if len({skill.name for skill in self.skills}) != len(self.skills):
            raise ValueError("ambiguous skill binding")
        if any(tool.startswith("mcp__") for tool in self.tools):
            raise ValueError("MCP tools require server pins")
        return self


class JudgePolicy(AgentRecord):
    targets: tuple[AgentTarget, ...] = ()
    sources: tuple[Source, ...] = ()
    tools: tuple[Name, ...] = ()
    mcp_servers: tuple[McpPin, ...] = ()
    subagents: tuple[Name, ...] = ()
    limits: AgentLimits = AgentLimits(tokens=4096, steps=4, seconds=60, parallelism=1)


def _check_judge(
    spec: AgentNodeSpec,
    agent: AgentConfig,
    policy: JudgePolicy,
    sources: tuple[Source, ...],
) -> None:
    if spec.target not in policy.targets:
        raise AgentRefused("judge provider denied")
    if not sources or not set(sources) <= set(policy.sources):
        raise AgentRefused("judge evidence denied")
    if not spec.limits.fits(policy.limits):
        raise AgentRefused("judge budget denied")
    if (
        agent.mcp is True
        or agent.trust_repo_config is True
        or agent.sandbox != "read_only"
        or agent.permission_mode != "plan"
        or agent.network_policy is MISSING
        or agent.network_policy.egress != ()
        or agent.workspace != Workspace(repo="local")
        or agent.model_fields_set
        - BASE_FIELDS
        - {
            "extensions",
            "system_prompt_append",
            "output_schema",
            "effort",
            "temperature",
        }
    ):
        raise AgentRefused("judge requires read_only")
    if agent.tool_policy is MISSING or not set(
        agent.tool_policy.allow
    ) <= READ_TOOLS.intersection(policy.tools):
        raise AgentRefused("judge tool denied")
    if any(
        not any(grant.permits(pin) for grant in policy.mcp_servers)
        for pin in spec.mcp_servers
    ):
        raise AgentRefused("judge MCP denied")
    if agent.subagents is not MISSING and any(
        child.name not in policy.subagents for child in agent.subagents
    ):
        raise AgentRefused("judge subagent denied")
    if agent.subagents is not MISSING and len(agent.subagents) >= min(
        spec.limits.steps, spec.limits.tokens
    ):
        raise AgentRefused("judge helper budget denied")


def _check_permissions(agent: AgentConfig) -> None:
    tools = agent.tool_policy
    network = agent.network_policy
    if (
        agent.extensions
        or agent.workspace.extensions
        or tools is MISSING
        or tools.extensions
        or network is MISSING
        or network.extensions
        or network.egress is MISSING
        or agent.mcp is True
        or agent.tools is not MISSING
        or agent.trust_repo_config is True
    ):
        raise AgentRefused("unsupported agent policy")
    if (
        any(tool_policy_refusals(tools))
        or set(tools.allow).intersection(tools.deny)
        or any(
            "*" in tool or "(" in tool or tool.startswith("mcp__")
            for tool in tools.allow + tools.deny
        )
        or agent.sandbox == "read_only"
        and not set(tools.allow) <= READ_TOOLS
    ):
        raise AgentRefused("tool policy denied")
    if agent.subagents is MISSING:
        return
    names = {child.name for child in agent.subagents}
    if len(names) != len(agent.subagents) or len(names) > 16:
        raise AgentRefused("duplicate or excessive subagents")
    for child in agent.subagents:
        if (
            child.extensions
            or not child.name.strip()
            or child.tools is MISSING
            or not set(child.tools) <= READ_TOOLS.intersection(tools.allow)
        ):
            raise AgentRefused("subagent rights denied")


def _check_worker(
    spec: AgentNodeSpec, agent: AgentConfig, worker: WorkerProfile
) -> None:
    if (
        agent.sandbox != worker.sandbox
        or agent.permission_mode != worker.permission_mode
    ):
        raise AgentRefused("sandbox or permission mode unavailable")
    if (
        agent.network_policy is MISSING
        or agent.network_policy.egress is MISSING
        or not set(agent.network_policy.egress) <= set(worker.egress)
    ):
        raise AgentRefused("network policy unavailable")
    workspace = agent.workspace
    if workspace != Workspace(repo="local") and (
        not project_name(workspace.repo)
        or workspace.repo not in worker.repositories
        or workspace.rev is MISSING
        or not commit_id(workspace.rev)
        or workspace.from_ref is not MISSING
    ):
        raise AgentRefused("workspace unavailable")
    if agent.tool_policy is MISSING or not set(agent.tool_policy.allow) <= set(
        worker.tools
    ):
        raise AgentRefused("tool unavailable")
    if not spec.limits.fits(worker.limits):
        raise AgentRefused("budget unavailable")
    if not set(spec.skills) <= set(worker.skills):
        raise AgentRefused("skill unavailable or digest mismatch")
    for pin in spec.mcp_servers:
        if not any(binding.permits(pin) for binding in worker.read_only_mcp):
            raise AgentRefused("MCP unavailable or pin mismatch")
    if agent.subagents is not MISSING and len(agent.subagents) > worker.max_subagents:
        raise AgentRefused("subagent unavailable")
    if (
        agent.model_fields_set
        - BASE_FIELDS
        - {"extensions"}
        - set(worker.optional_fields)
    ):
        raise AgentRefused("agent option unavailable")


def authorize_judge(
    spec: AgentNodeSpec, policy: JudgePolicy, sources: tuple[Source, ...]
) -> None:
    agent = spec.agent
    _check_judge(spec, agent, JudgePolicy.model_validate(policy), sources)
    _check_permissions(agent)


def preflight_agent(
    spec: AgentNodeSpec,
    discovery: Discovery | tuple[str, ...],
    workers: tuple[WorkerProfile, ...],
    *,
    judge_policy: JudgePolicy | None = None,
    sources: tuple[Source, ...] = (),
) -> AgentJob:
    spec = AgentNodeSpec.model_validate(spec)
    agent = spec.agent
    target = spec.target
    registered = (
        tuple(
            item.name
            for item in discovery.providers
            if item.protocol == ProtocolName.HARNESS
        )
        if isinstance(discovery, Discovery)
        else discovery
    )
    if registered.count(target.harness) != 1:
        raise AgentRefused("harness unavailable")
    if sources and judge_policy is None:
        raise AgentRefused("judge policy required")
    if judge_policy is not None:
        authorize_judge(spec, judge_policy, sources)
    else:
        _check_permissions(agent)
    refusal = AgentRefused("model or provider unavailable")
    for candidate in workers:
        worker = WorkerProfile.model_validate(candidate)
        if worker.target != target:
            continue
        try:
            _check_worker(spec, agent, worker)
        except AgentRefused as error:
            refusal = error
            continue
        return AgentJob(
            worker_id=worker.worker_id,
            spec=spec,
            origin="judge" if judge_policy is not None else "production",
        )
    raise refusal
