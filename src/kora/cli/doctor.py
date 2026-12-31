import asyncio
import enum
import json
from collections.abc import Mapping
from dataclasses import dataclass

from kora.cli.app import CLI_COMPONENT
from kora.ir.agent_workspace import PersonalHarness
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.personal_capabilities import (
    NO_REQUIREMENTS,
    CapabilityProbe,
    CapabilityRequirements,
)

DOCTOR_CHECK_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        name="cli.doctor_check_finished",
        component=CLI_COMPONENT,
        level=Level.DEBUG,
        message="a doctor check finished",
        fields={
            "check": FieldKind.STRING,
            "status": FieldKind.STRING,
            "reason": FieldKind.STRING,
            "harness": FieldKind.STRING,
        },
    )
)
DOCTOR_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        name="cli.doctor_finished",
        component=CLI_COMPONENT,
        level=Level.INFO,
        message="doctor finished",
        fields={
            "passed": FieldKind.INTEGER,
            "failed": FieldKind.INTEGER,
            "exit_code": FieldKind.INTEGER,
        },
    )
)

DOCTOR_PASSED: int = 0
DOCTOR_FAILED: int = 1


class CheckName(enum.StrEnum):
    VERSION = "version"
    CEL = "cel"
    PLATFORM = "platform"
    SERVICE = "service"
    DATABASE = "database"
    STATE_ROOT = "state_root"
    INSTALLATION = "installation"
    HARNESS = "harness"
    CAPABILITIES = "capabilities"


class CheckStatus(enum.StrEnum):
    PASSED = "passed"
    FAILED = "failed"


@dataclass(frozen=True)
class CheckResult:
    name: CheckName
    status: CheckStatus
    reason: str | None
    detail: str | None
    subject: str | None = None

    @classmethod
    def passed(
        cls, name: CheckName, detail: str, subject: str | None = None
    ) -> "CheckResult":
        return cls(name, CheckStatus.PASSED, None, detail, subject)

    @classmethod
    def failed(
        cls,
        name: CheckName,
        reason: str,
        subject: str | None = None,
        *,
        detail: str | None = None,
    ) -> "CheckResult":
        return cls(name, CheckStatus.FAILED, reason, detail, subject)

    def view(self) -> dict[str, str | None]:
        return {
            "check": self.name.value,
            "status": self.status.value,
            "reason": self.reason,
            "detail": self.detail,
            **(
                {"harness": self.subject}
                if self.name in (CheckName.HARNESS, CheckName.CAPABILITIES)
                else {}
            ),
        }

    def line(self) -> str:
        label = self.name.value
        if self.subject is not None:
            label += f" {self.subject}"
        if self.status is CheckStatus.PASSED:
            return f"{label} passed {self.detail}"
        hint = f". {self.detail}" if self.detail else ""
        return f"{label} failed {self.reason}{hint}"


async def capability_checks(
    harness: PersonalHarness,
    environment: Mapping[str, str],
    probe: CapabilityProbe | None = None,
    requirements: CapabilityRequirements = NO_REQUIREMENTS,
) -> tuple[CheckResult, ...]:
    if probe is None:
        if requirements == NO_REQUIREMENTS:
            return ()
        return (
            CheckResult.failed(CheckName.CAPABILITIES, "probe_unavailable", harness),
        )
    report = await asyncio.to_thread(probe, harness, environment, requirements)
    name = CheckName.CAPABILITIES
    if report.invalid_config:
        return (
            CheckResult.failed(
                name,
                "personal_capability_config_invalid",
                harness,
                detail="Check your harness configuration and file permissions.",
            ),
        )
    if report.failure:
        return (
            CheckResult.failed(
                name,
                report.failure,
                harness,
                detail=(
                    f"Missing required plugins {report.missing_plugins}, "
                    f"MCP servers {report.missing_mcp_servers}, "
                    f"media tools {report.missing_media_tools}."
                ),
            ),
        )
    tools = ", ".join(report.media_tools) or "none"
    return (
        CheckResult.passed(
            name,
            f"Configured plugins {report.plugins}, MCP servers {report.mcp_servers}. "
            f"Local media tools {tools}. Connections have not been tested.",
            harness,
        ),
    )


@dataclass(frozen=True)
class DoctorReport:
    checks: tuple[CheckResult, ...]

    @property
    def failed(self) -> int:
        return sum(1 for check in self.checks if check.status is CheckStatus.FAILED)

    @property
    def passed(self) -> int:
        return len(self.checks) - self.failed

    @property
    def exit_code(self) -> int:
        return DOCTOR_FAILED if self.failed else DOCTOR_PASSED

    def render(self, *, as_json: bool) -> str:
        if as_json:
            return json.dumps(
                {
                    "status": (
                        CheckStatus.FAILED if self.failed else CheckStatus.PASSED
                    ).value,
                    "checks": [check.view() for check in self.checks],
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        return "\n".join(check.line() for check in self.checks)
