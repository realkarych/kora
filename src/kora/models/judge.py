import json
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, field_validator, model_validator

from kora.ir.config import AgentConfig
from kora.models.errors import WireRecord
from kora.models.run_events import RunIdentity
from kora.protocols.agent_node import (
    AgentLimits,
    AgentNodeSpec,
    AgentRecord,
    McpPin,
    Name,
    SkillPin,
)
from kora.protocols.eval_cases import Behavior, Reference
from kora.protocols.evaluator import Check
from kora.protocols.identity import Count, Identifier, Instant, Sha256
from kora.protocols.judge import Label, Rubric


class JudgeDefinition(AgentRecord):
    agent: AgentConfig
    rubric: Rubric
    provider: Name
    limits: AgentLimits
    skills: Annotated[tuple[SkillPin, ...], Field(max_length=16)] = ()
    mcp_servers: Annotated[tuple[McpPin, ...], Field(max_length=16)] = ()

    def freeze(self) -> AgentNodeSpec:
        return AgentNodeSpec.freeze(
            self.agent,
            provider=self.provider,
            limits=self.limits,
            skills=self.skills,
            mcp_servers=self.mcp_servers,
        )


class JudgeAction(WireRecord):
    definition: JudgeDefinition

    @field_validator("definition", mode="before")
    @classmethod
    def definition_from_json(cls, value: object) -> JudgeDefinition:
        if isinstance(value, JudgeDefinition):
            return value
        return JudgeDefinition.model_validate_json(json.dumps(value, allow_nan=False))


class JudgePreflight(JudgeAction):
    action: Literal["judge_preflight"]


class JudgeRun(JudgeAction):
    action: Literal["judge"]
    expected: Behavior
    blind_label: Label | None = None


class JudgeSample(WireRecord):
    run_id: RunIdentity
    key: Reference


class JudgeCalibrate(JudgeAction):
    action: Literal["judge_calibrate"]
    target_key: Reference | None = None
    samples: Annotated[tuple[JudgeSample, ...], Field(min_length=1, max_length=16)]

    @model_validator(mode="after")
    def unique_runs(self) -> Self:
        if len({sample.run_id for sample in self.samples}) != len(self.samples):
            raise ValueError("duplicate calibration run")
        return self


class JudgeUsage(WireRecord):
    origin: Literal["judge"] = "judge"
    adapter: Identifier
    input_tokens: Count
    output_tokens: Count
    cost_microusd: Count | None


class JudgeOutcome(WireRecord):
    delivery_id: Sha256
    rubric_version: Identifier
    rubric_digest: Sha256
    settings_digest: Sha256
    request_digest: Sha256
    harness: Identifier
    model: Identifier
    provider: Name
    check: Literal["pass"]
    status: Literal["unavailable", "error", "usage_blocked", "uncalibrated"]
    uncalibrated: Literal[True] = True
    label: Label | None = None
    blind_label: Label | None = None
    citations: tuple[Identifier, ...] = ()
    usage: JudgeUsage | None = None


class JudgeReport(WireRecord):
    action: Literal["judge_preflight", "judge", "judge_calibrate"]
    status: Literal[
        "ready",
        "refused",
        "unavailable",
        "deterministic_failure",
        "checker_error",
        "insufficient_evidence",
        "uncalibrated",
        "calibrated",
    ]
    reason: str | None = None
    settings_digest: Sha256 | None = None
    check: Check | None = None
    uncalibrated: StrictBool = True
    assessment: Label | Literal["needs_human_review"] | None = None
    evidence_expires_at: Instant | None = None
    agreement: str | None = None
    false_passes: Count | None = None
    false_fails: Count | None = None
    disagreements: tuple[RunIdentity, ...] = ()
