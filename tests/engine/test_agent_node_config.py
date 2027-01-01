import pytest
from pydantic import MISSING, ValidationError

from kora.engine.agent_node_config import (
    AgentNodeSpec,
    AgentRefused,
    JudgePolicy,
    WorkerProfile,
    preflight_agent,
)
from kora.engine.judge import JudgeProfile
from kora.ir.config import AgentConfig
from kora.protocols.agent_node import AgentBudget, AgentLimits, McpPin, SkillPin
from kora.protocols.loading import Discovery
from kora.protocols.metadata import ProtocolName, ProviderMetadata

LIMITS = AgentLimits(tokens=4096, steps=4, seconds=60, parallelism=2)
SKILL = SkillPin.observed("skills/root-cause-review/SKILL.md", b"Check cause")
SERVER = McpPin.observed(
    name="ci_logs",
    transport="http",
    digest="b" * 64,
    tools_list={"tools": [{"name": "fetch", "inputSchema": {"type": "object"}}]},
    read_only_tools=("fetch",),
)
CHILD = {
    "name": "log_checker",
    "prompt": "Check this quote",
    "description": "Quote check",
    "tools": ["Read"],
}


def installed(*names: str) -> Discovery:
    return Discovery(
        providers=tuple(
            ProviderMetadata(
                ProtocolName.HARNESS,
                name,
                object,
                {"type": "object", "additionalProperties": False},
                "1",
            )
            for name in names
        ),
        failures=(),
    )


def review_spec(**changes: object) -> AgentNodeSpec:
    config = AgentConfig.model_validate(
        {
            "harness": "claude",
            "model": "claude-sonnet-5-5",
            "prompt": "Find the cause",
            "system_prompt_append": "Use confirmed facts",
            "workspace": {"repo": "local"},
            "skills": [SKILL.name],
            "mcp_servers": {
                SERVER.name: {"type": "http", "digest": "sha256:" + SERVER.digest}
            },
            "tool_policy": {"allow": ["Read", "Grep"]},
            "subagents": [CHILD],
            **changes,
        }
    )
    return AgentNodeSpec.freeze(
        config,
        provider="anthropic",
        limits=LIMITS,
        skills=(SKILL,),
        mcp_servers=(SERVER,),
    )


SPEC = review_spec()
DISCOVERY = installed("codex", "claude", "pi")
REVIEWER = WorkerProfile(
    target=SPEC.target,
    worker_id="review",
    sandbox="read_only",
    permission_mode="plan",
    tools=("Read", "Grep"),
    skills=(SKILL,),
    read_only_mcp=(SERVER,),
    max_subagents=1,
    optional_fields=("system_prompt_append",),
    limits=LIMITS,
)
POLICY = JudgePolicy(
    targets=(SPEC.target,),
    sources=("log",),
    tools=("Read", "Grep"),
    mcp_servers=(SERVER,),
    subagents=("log_checker",),
    limits=LIMITS,
)


@pytest.mark.parametrize("harness", ["codex", "pi", "future_backend"])
def test_registry_controls_the_harness_for_both_roles(harness: str) -> None:
    discovery = installed(harness)
    spec = review_spec(harness=harness, model="custom-model")
    policy = POLICY.model_copy(update={"targets": (spec.target,)})
    worker = REVIEWER.model_copy(update={"target": spec.target})
    workers = (REVIEWER, worker)

    ordinary = preflight_agent(spec, discovery, workers)
    review = preflight_agent(
        spec, discovery, workers, judge_policy=policy, sources=("log",)
    )

    assert ordinary.spec == review.spec == spec
    assert ordinary.origin == "production"
    assert review.origin == "judge"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"skills": ()}, "skill"),
        ({"skills": (SKILL.model_copy(update={"sha256": "c" * 64}),)}, "skill"),
        ({"read_only_mcp": ()}, "MCP"),
        ({"read_only_mcp": (SERVER.model_copy(update={"digest": "d" * 64}),)}, "MCP"),
        (
            {
                "read_only_mcp": (
                    SERVER.model_copy(update={"tools_list_sha256": "d" * 64}),
                )
            },
            "MCP",
        ),
        ({"read_only_mcp": (SERVER.model_copy(update={"tools": ("other",)}),)}, "MCP"),
        ({"max_subagents": 0}, "subagent"),
        ({"tools": ("Read",)}, "tool"),
        ({"optional_fields": ()}, "option"),
        ({"sandbox": "workspace_write"}, "sandbox"),
        ({"permission_mode": "bypass"}, "permission"),
        ({"limits": LIMITS.model_copy(update={"steps": 1})}, "budget"),
        ({"target": SPEC.target.model_copy(update={"model": "other"})}, "model"),
        ({"target": SPEC.target.model_copy(update={"provider": "other"})}, "provider"),
    ],
)
def test_both_roles_require_one_compatible_worker(
    changes: dict[str, object], reason: str
) -> None:
    workers = (REVIEWER.model_copy(update=changes),)

    with pytest.raises(AgentRefused, match=reason) as ordinary:
        preflight_agent(SPEC, DISCOVERY, workers)
    with pytest.raises(AgentRefused, match=reason) as review:
        preflight_agent(SPEC, DISCOVERY, workers, judge_policy=POLICY, sources=("log",))

    assert str(ordinary.value) == str(review.value)


def test_no_partial_worker_capability_union_or_harness_fallback() -> None:
    without_skill = REVIEWER.model_copy(update={"skills": ()})
    without_server = REVIEWER.model_copy(update={"read_only_mcp": ()})

    with pytest.raises(AgentRefused, match="MCP") as partial:
        preflight_agent(SPEC, DISCOVERY, (without_skill, without_server))
    with pytest.raises(AgentRefused, match="harness"):
        preflight_agent(SPEC, installed("codex"), (REVIEWER,))
    chosen = preflight_agent(SPEC, DISCOVERY, (without_skill, without_server, REVIEWER))

    assert "ci_logs" not in str(partial.value)
    assert chosen.spec.target == SPEC.target


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"sandbox": "workspace_write"}, "read_only"),
        ({"permission_mode": "accept_edits"}, "read_only"),
        ({"network_policy": {"egress": ["external"]}}, "read_only"),
        ({"workspace": {"repo": "checkout", "rev": "c" * 40}}, "read_only"),
        ({"env": {"OVERRIDE": "1"}}, "read_only"),
        ({"secret_env": {"TOKEN": "TOKEN"}}, "read_only"),
        ({"hooks": {}}, "read_only"),
        ({"trust_repo_config": True}, "read_only"),
        ({"mcp": True}, "read_only"),
        ({"tool_policy": {"allow": ["Write"]}}, "tool"),
        ({"tool_policy": {"allow": ["approve"]}}, "tool"),
        ({"tool_policy": {"allow": ["Bash"]}}, "tool"),
        ({"tool_policy": {"allow": ["Read"], "deny": ["Read"]}}, "tool"),
        ({"subagents": [{**CHILD, "tools": ["Write"]}]}, "subagent rights"),
        ({"subagents": [{**CHILD, "tools": ["Glob"]}]}, "subagent rights"),
        ({"subagents": [CHILD, CHILD]}, "duplicate"),
    ],
)
def test_judge_cannot_inherit_privileges(
    changes: dict[str, object], reason: str
) -> None:
    spec = review_spec(**changes)

    with pytest.raises(AgentRefused, match=reason) as error:
        preflight_agent(
            spec, DISCOVERY, (REVIEWER,), judge_policy=POLICY, sources=("log",)
        )

    assert "TOKEN" not in str(error.value)


@pytest.mark.parametrize(
    ("policy", "reason"),
    [
        (JudgePolicy(), "provider"),
        (POLICY.model_copy(update={"targets": ()}), "provider"),
        (POLICY.model_copy(update={"sources": ("diff",)}), "evidence"),
        (POLICY.model_copy(update={"tools": ()}), "tool"),
        (POLICY.model_copy(update={"mcp_servers": ()}), "MCP"),
        (POLICY.model_copy(update={"subagents": ()}), "subagent"),
        (
            POLICY.model_copy(
                update={"limits": LIMITS.model_copy(update={"tokens": 1})}
            ),
            "budget",
        ),
    ],
)
def test_judge_needs_every_independent_opt_in(policy: JudgePolicy, reason: str) -> None:
    workers = (REVIEWER,)

    normal = preflight_agent(SPEC, DISCOVERY, workers)
    with pytest.raises(AgentRefused, match=reason):
        preflight_agent(SPEC, DISCOVERY, workers, judge_policy=policy, sources=("log",))

    assert normal.spec == SPEC


def test_snapshot_covers_ir_fields_and_rejects_relabeling() -> None:
    profile = JudgeProfile.bind(SPEC)
    agent = SPEC.agent
    assert agent.mcp_servers is not MISSING

    agent.mcp_servers.clear()
    changed = JudgeProfile.bind(
        review_spec(system_prompt_append="Different instructions")
    )
    restored = JudgeProfile.model_validate_json(profile.model_dump_json())
    with pytest.raises(ValidationError, match="does not match"):
        JudgeProfile.model_validate({**profile.model_dump(), "model": "replacement"})

    assert restored == profile
    assert restored.agent is not None
    assert restored.agent.agent.mcp_servers
    assert restored.settings_digest != changed.settings_digest
    assert SPEC.digest == restored.settings_digest


def test_unpinned_resources_and_ambient_subagents_are_rejected() -> None:
    agent = SPEC.agent

    with pytest.raises(ValidationError, match="skill pin"):
        AgentNodeSpec.freeze(agent, provider="anthropic", limits=LIMITS)
    with pytest.raises(ValidationError, match="MCP pin"):
        AgentNodeSpec.freeze(
            agent, provider="anthropic", limits=LIMITS, skills=(SKILL,)
        )
    with pytest.raises(ValidationError, match="unknown field") as error:
        review_spec(subagents=[{**CHILD, "subagents": [CHILD]}])

    assert error.value.error_count() == 1


def test_manifest_drift_and_hint_do_not_authorize_tools() -> None:
    manifest = {
        "tools": [
            {"name": "fetch"},
            {"name": "publish", "annotations": {"readOnlyHint": True}},
        ]
    }

    observed = McpPin.observed(
        name=SERVER.name,
        transport="http",
        digest=SERVER.digest,
        tools_list=manifest,
        read_only_tools=("fetch",),
    )
    attempted = observed.model_copy(update={"tools": ("publish",)})

    assert not observed.permits(SERVER)
    assert not observed.permits(attempted)


def test_parent_and_children_share_slots_tokens_steps_and_deadline() -> None:
    now = [0.0]
    limits = AgentLimits(tokens=12, steps=3, seconds=5, parallelism=2)
    budget = AgentBudget(SPEC.model_copy(update={"limits": limits}), lambda: now[0])

    with (
        budget.step(5) as parent,
        budget.step(5, subagent="log_checker") as child,
        pytest.raises(ValueError, match="exhausted"),
    ):
        with budget.step(1):
            pytest.fail("third parallel step admitted")
    with pytest.raises(ValueError, match="exhausted"), budget.step(3):
        pytest.fail("token overspend")
    with pytest.raises(TimeoutError), budget.step(1):
        now[0] = 5

    assert parent.timeout_seconds == child.timeout_seconds == 5
    assert parent.tools == ("Read", "Grep")
    assert child.tools == ("Read",)
    assert not child.mcp_servers
    assert child.read_only


def test_failed_step_releases_slot_and_consumes_reservation() -> None:
    limits = AgentLimits(tokens=10, steps=2, seconds=5, parallelism=1)
    budget = AgentBudget(SPEC.model_copy(update={"limits": limits}))

    with pytest.raises(RuntimeError, match="cancelled"), budget.step(1):
        raise RuntimeError("cancelled")
    with budget.step(1) as available:
        pass
    with pytest.raises(ValueError, match="exhausted"), budget.step(1):
        pytest.fail("excess step")

    assert available.timeout_seconds > 0


def test_disabled_ambient_settings_do_not_grant_access() -> None:
    spec = review_spec(mcp=False, trust_repo_config=False)

    job = preflight_agent(
        spec, DISCOVERY, (REVIEWER,), judge_policy=POLICY, sources=("log",)
    )
    with pytest.raises(AgentRefused, match="policy required"):
        preflight_agent(spec, DISCOVERY, (REVIEWER,), sources=("log",))
    with (
        pytest.raises(ValueError, match="unknown subagent"),
        AgentBudget(job.spec).step(1, subagent="other"),
    ):
        pytest.fail("undeclared child admitted")

    assert job.spec.agent.sandbox == "read_only"


@pytest.mark.parametrize(
    "manifest",
    [
        {"tools": [{"name": "fetch"}], "nextCursor": "more"},
        {"tools": [{"name": "fetch"}, {"name": "fetch"}]},
        {"tools": [{"name": "missing"}]},
    ],
)
def test_incomplete_or_ambiguous_tools_list_is_refused(
    manifest: dict[str, object],
) -> None:
    expected = SERVER.tools

    with pytest.raises(ValueError, match="MCP") as error:
        McpPin.observed(
            name="ci_logs",
            transport="http",
            digest=SERVER.digest,
            tools_list=manifest,
            read_only_tools=expected,
        )

    assert "fetch" not in str(error.value)


def test_snapshot_binds_explicit_sampling_and_effort() -> None:
    spec = review_spec(effort="xhigh", temperature=0.25)

    restored = AgentNodeSpec.model_validate_json(spec.model_dump_json())

    assert restored.effort == "xhigh"
    assert restored.temperature == 0.25
    assert SPEC.effort is SPEC.temperature is None
    assert restored.digest != review_spec(effort="high", temperature=0.25).digest
    assert restored.digest != review_spec(effort="xhigh", temperature=0.5).digest


@pytest.mark.parametrize("tools", [False, True])
def test_explicit_tools_setting_is_refused_on_preflight_and_dispatch(
    tools: bool,
) -> None:
    spec = review_spec(tools=tools)
    advertises_tools = REVIEWER.model_copy(
        update={"optional_fields": ("system_prompt_append", "tools")}
    )

    with pytest.raises(AgentRefused, match="unsupported agent policy"):
        preflight_agent(spec, DISCOVERY, (advertises_tools,))
    with pytest.raises(AgentRefused, match="read_only"):
        preflight_agent(
            spec,
            DISCOVERY,
            (advertises_tools,),
            judge_policy=POLICY,
            sources=("log",),
        )
    with pytest.raises(ValueError, match="unsupported tools setting"):
        AgentBudget(spec)
    ordinary = preflight_agent(SPEC, DISCOVERY, (advertises_tools,))
    judge = preflight_agent(
        SPEC,
        DISCOVERY,
        (advertises_tools,),
        judge_policy=POLICY,
        sources=("log",),
    )
    budget = AgentBudget(SPEC)

    assert ordinary.spec == judge.spec == SPEC
    assert ordinary.origin == "production"
    assert judge.origin == "judge"
    with budget.step(1) as grant:
        assert grant.tools == ("Read", "Grep")
