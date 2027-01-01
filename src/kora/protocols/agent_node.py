import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic
from typing import Annotated, Literal, Self

from pydantic import (
    MISSING,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from kora.ir.config import AgentConfig, Effort, ResourceName
from kora.ir.json import parse_json_object
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Identifier, Sha256
from kora.protocols.metadata import is_provider_name

Name = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$")]
Positive = Annotated[int, Field(gt=0, le=2**31 - 1)]


class AgentRecord(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


class AgentTarget(AgentRecord):
    harness: Identifier
    model: Identifier
    provider: Name

    def __hash__(self) -> int:
        return hash((self.harness, self.model, self.provider))

    @field_validator("harness")
    @classmethod
    def registered_name(cls, value: str) -> str:
        if not is_provider_name(value):
            raise ValueError("invalid harness name")
        return value


class AgentLimits(AgentRecord):
    tokens: Positive
    steps: Positive
    seconds: Positive
    parallelism: Positive

    def fits(self, limit: Self) -> bool:
        return (
            self.tokens <= limit.tokens
            and self.steps <= limit.steps
            and self.seconds <= limit.seconds
            and self.parallelism <= limit.parallelism
        )


class SkillPin(AgentRecord):
    name: Annotated[ResourceName, Field(max_length=512)]
    sha256: Sha256

    @classmethod
    def observed(cls, name: str, content: bytes) -> Self:
        return cls(name=name, sha256=sha256(content).hexdigest())


class McpPin(AgentRecord):
    name: Name
    transport: Literal["stdio", "http"]
    digest: Sha256
    tools_list_sha256: Sha256
    tools: Annotated[tuple[Name, ...], Field(min_length=1, max_length=128)]

    @classmethod
    def observed(
        cls,
        *,
        name: str,
        transport: Literal["http", "stdio"],
        digest: str,
        tools_list: object,
        read_only_tools: tuple[str, ...],
    ) -> Self:
        manifest = parse_json_object(tools_list)
        entries = manifest.get("tools")
        if not isinstance(entries, list) or "nextCursor" in manifest:
            raise ValueError("incomplete MCP manifest")
        names: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("invalid MCP tool")
            tool = entry.get("name")
            if not isinstance(tool, str) or not tool or tool in names:
                raise ValueError("ambiguous MCP tool")
            names.add(tool)
        if not set(read_only_tools) <= names:
            raise ValueError("MCP tool unavailable")
        content = json.dumps(
            manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return cls(
            name=name,
            transport=transport,
            digest=digest,
            tools_list_sha256=sha256(content.encode()).hexdigest(),
            tools=read_only_tools,
        )

    @model_validator(mode="after")
    def distinct_tools(self) -> Self:
        if len(set(self.tools)) != len(self.tools) or "__" in self.name:
            raise ValueError("ambiguous MCP tools")
        return self

    def permits(self, requested: Self) -> bool:
        return (
            self.name == requested.name
            and self.transport == requested.transport
            and self.digest == requested.digest
            and self.tools_list_sha256 == requested.tools_list_sha256
            and set(requested.tools) <= set(self.tools)
        )


class AgentNodeSpec(AgentRecord):
    agent_json: Annotated[str, Field(max_length=1048576)]
    provider: Name
    limits: AgentLimits
    skills: Annotated[tuple[SkillPin, ...], Field(max_length=16)] = ()
    mcp_servers: Annotated[tuple[McpPin, ...], Field(max_length=16)] = ()

    @classmethod
    def freeze(
        cls,
        agent: AgentConfig,
        *,
        provider: str,
        limits: AgentLimits,
        skills: tuple[SkillPin, ...] = (),
        mcp_servers: tuple[McpPin, ...] = (),
    ) -> Self:
        return cls(
            agent_json=agent.model_dump_json(),
            provider=provider,
            limits=limits,
            skills=skills,
            mcp_servers=mcp_servers,
        )

    @field_validator("mcp_servers")
    @classmethod
    def order_servers(cls, pins: tuple[McpPin, ...]) -> tuple[McpPin, ...]:
        return tuple(sorted(pins, key=lambda item: item.name))

    @field_validator("agent_json")
    @classmethod
    def canonical_agent(cls, value: str) -> str:
        config = AgentConfig.model_validate_json(value)
        data = parse_json_object(config.model_dump(mode="json"))
        data.setdefault("sandbox", "read_only")
        data.setdefault("permission_mode", "plan")
        data.setdefault("network_policy", {"egress": []})
        data.setdefault("tool_policy", {"allow": [], "deny": []})
        return json.dumps(
            data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    @property
    def agent(self) -> AgentConfig:
        return AgentConfig.model_validate_json(self.agent_json)

    @property
    def effort(self) -> Effort | None:
        effort = self.agent.effort
        return None if effort is MISSING else effort

    @property
    def temperature(self) -> float | None:
        temperature = self.agent.temperature
        return None if temperature is MISSING else temperature

    @property
    def target(self) -> AgentTarget:
        agent = self.agent
        if agent.model is MISSING:
            raise ValueError("missing model")
        return AgentTarget(
            harness=agent.harness, model=agent.model, provider=self.provider
        )

    @model_validator(mode="after")
    def check_pins(self) -> Self:
        _ = self.target
        agent = self.agent
        names = () if agent.skills is MISSING else agent.skills
        if tuple(pin.name for pin in self.skills) != names:
            raise ValueError("missing or mismatched skill pin")
        servers = {} if agent.mcp_servers is MISSING else agent.mcp_servers
        if tuple(pin.name for pin in self.mcp_servers) != tuple(servers):
            raise ValueError("missing or mismatched MCP pin")
        for pin in self.mcp_servers:
            server = servers[pin.name]
            if (
                server.type != pin.transport
                or server.digest != "sha256:" + pin.digest
                or set(server.model_dump()) != {"type", "digest"}
            ):
                raise ValueError("expected logical MCP binding with pinned digest")
        return self

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


@dataclass(frozen=True)
class StepGrant:
    timeout_seconds: float
    tokens: int
    tools: tuple[str, ...]
    mcp_servers: tuple[McpPin, ...]
    read_only: bool


class AgentBudget:
    def __init__(
        self, spec: AgentNodeSpec, clock: Callable[[], float] = monotonic
    ) -> None:
        agent = spec.agent
        limits = spec.limits
        if agent.tool_policy is MISSING:
            raise ValueError("missing tool policy")
        if agent.tools is not MISSING:
            raise ValueError("unsupported tools setting")
        self._tools = agent.tool_policy.allow
        self._read_only = agent.sandbox == "read_only"
        self._servers = spec.mcp_servers
        children = () if agent.subagents is MISSING else agent.subagents
        self._children = {
            child.name: child.tools for child in children if child.tools is not MISSING
        }
        self._clock = clock
        self._deadline = clock() + limits.seconds
        self._tokens = limits.tokens
        self._steps = limits.steps
        self._slots = limits.parallelism
        self._lock = Lock()

    @contextmanager
    def step(
        self, tokens: int, *, subagent: str | None = None
    ) -> Generator[StepGrant, None, None]:
        if subagent is not None and subagent not in self._children:
            raise ValueError("unknown subagent")
        with self._lock:
            remaining = self._deadline - self._clock()
            if (
                type(tokens) is not int
                or not 0 < tokens <= self._tokens
                or not self._steps
                or not self._slots
                or remaining <= 0
            ):
                raise ValueError("agent budget exhausted")
            self._tokens -= tokens
            self._steps -= 1
            self._slots -= 1
        try:
            yield StepGrant(
                remaining,
                tokens,
                self._tools if subagent is None else self._children[subagent],
                self._servers if subagent is None else (),
                self._read_only or subagent is not None,
            )
            if self._clock() >= self._deadline:
                raise TimeoutError("agent deadline reached")
        finally:
            with self._lock:
                self._slots += 1


class AgentJob(AgentRecord):
    worker_id: Identifier
    spec: AgentNodeSpec
    origin: Literal["production", "judge"]
