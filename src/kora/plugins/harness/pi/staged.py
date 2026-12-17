from typing import Annotated, ClassVar, Literal, NoReturn, Protocol, runtime_checkable

from pydantic import Field

from kora.ir import ConfigWarning, ErrorClass
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import lexical_depth_valid, valid_scalars
from kora.observability import CATALOG, EventSpec, Level
from kora.plugins.harness.pi.bridge_protocol import MAX_FRAME_BYTES, MAX_PROMPT_BYTES
from kora.plugins.harness.pi.deployment import CONFIG_SCHEMA
from kora.protocols.common import BoundaryModel, ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import (
    DenialSample,
    EventSink,
    EventSummary,
    HarnessCapabilities,
    LaunchContext,
    OutputCandidate,
    PermissionDeniedData,
    RunnerOutcome,
    SessionInputs,
    SessionResult,
    SessionSpec,
    UnconfirmedSample,
)
from kora.protocols.metadata import ProtocolName, ProviderMetadata
from kora.protocols.policy import PolicyClient
from kora.protocols.vcs import WorkspaceTarget
from kora.runner.outcome import CAUSE_CLASSES

PI_SUITE_VERSION: str = "1.10.0"
COMPONENT = CATALOG.register_component("harness.pi")
STAGED_REFUSED = CATALOG.register(
    EventSpec(
        "harness.pi.staged_refused",
        COMPONENT,
        Level.INFO,
        "the staged Pi SDK refused the session",
        {},
    )
)


class PiSuiteInput(BoundaryModel):
    prompt: Annotated[str, Field(min_length=1, max_length=MAX_PROMPT_BYTES, repr=False)]
    append: Annotated[str, Field(max_length=MAX_PROMPT_BYTES)] | None = Field(
        repr=False
    )
    max_events: Literal[3] | None


class PiSuiteOutcome(BoundaryModel):
    status: Literal["completed", "failed", "max_events"]
    terminal: Annotated[str, Field(max_length=MAX_FRAME_BYTES)] | None = Field(
        repr=False
    )
    usage: Annotated[tuple[UsageRow, ...], Field(max_length=1)]
    coverage: UsageCoverage


class PiSuiteSummary(BoundaryModel):
    outcome: PiSuiteOutcome
    denials: tuple[PermissionDeniedData, ...]
    turns: int
    status_code: int | None = None


@runtime_checkable
class PiSuiteDriver(LaunchContext, Protocol):
    @property
    def configuration(self) -> bool: ...

    async def run_pi(
        self, inputs: PiSuiteInput, policy: PolicyClient, sink: EventSink
    ) -> PiSuiteSummary: ...


def suite_refused(code: str) -> KoraProtocolError:
    return KoraProtocolError(code, "The isolated Pi attempt was refused.", False, {})


class PiHarness:
    name: ClassVar[str] = "pi"
    config_schema: ClassVar[JsonObject] = CONFIG_SCHEMA
    egress_hosts: ClassVar[tuple[str, ...]] = ("api.anthropic.com",)
    tested_versions: ClassVar[str] = f"=={PI_SUITE_VERSION}"
    reserved_env: ClassVar[tuple[str, ...]] = (
        "HOME",
        "TMPDIR",
        "PI_OFFLINE",
        "NODE_OPTIONS",
    )

    def capabilities(self) -> HarnessCapabilities:
        return HarnessCapabilities(
            resume=False, reports_usage_per_turn=False, policy_coverage=frozenset()
        )

    def check_config(self, config: JsonObject) -> list[ConfigWarning]:
        return []

    def installed_version(self) -> str:
        return PI_SUITE_VERSION

    def build_session_spec(
        self,
        config: JsonObject,
        workspace: WorkspaceTarget,
        feedback: None,
        *,
        inputs: SessionInputs,
    ) -> SessionSpec:
        limit = inputs.limits.max_events
        return SessionSpec.model_validate(
            {
                "harness": self.name,
                "adapter_version": self.installed_version(),
                "options": {
                    "append": config.get("system_prompt_append"),
                    "max_events": limit if isinstance(limit, int) else None,
                },
                "files": (),
                "prompt": inputs.prompt,
                "resume_handle": None,
                "price_table_id": inputs.price_table_id,
                "price_table": inputs.price_table.model_dump(mode="json"),
            }
        )

    async def run(
        self,
        spec: SessionSpec,
        policy: PolicyClient,
        sink: EventSink,
        launches: LaunchContext,
    ) -> SessionResult:
        if not isinstance(launches, PiSuiteDriver):
            raise suite_refused("pi_stage_unavailable")
        options = spec.options | {"prompt": spec.prompt}
        if not launches.configuration:
            options["append"] = None
        inputs = PiSuiteInput.model_validate(options)
        summary = await launches.run_pi(inputs, policy, sink)
        status = summary.outcome.status
        cause = "max_events" if status == "max_events" else "completed"
        if status == "completed":
            sink.emit(
                "result",
                {"subtype": "success", "is_error": False, "terminal_reason": None},
            )
        return self.finalise(summary, RunnerOutcome(cause, "none", None, None))

    def report_failure(
        self, result: SessionResult, context: ProtocolContext
    ) -> NoReturn:
        if result.error_class is not ErrorClass.HARNESS_ERROR:
            raise ValueError("staged_pi_failure_unproven")
        context.logger.emit(STAGED_REFUSED)
        raise suite_refused("pi_session_refused")

    def finalise(self, summary: EventSummary, outcome: RunnerOutcome) -> SessionResult:
        if not isinstance(summary, PiSuiteSummary):
            raise suite_refused("pi_summary_foreign")
        native = summary.outcome
        terminal = native.terminal if native.status == "completed" else None
        output = None
        if terminal and lexical_depth_valid(terminal.encode(), 32):
            output = OutputCandidate.from_result_text(terminal)
        if output is not None and not valid_scalars(output.value):
            output = None
        error = ErrorClass.HARNESS_ERROR if native.status == "failed" else None
        if outcome.cause != "completed":
            error = CAUSE_CLASSES[outcome.cause]
            output = None
        return SessionResult(
            harness=self.name,
            session_id=None,
            installed_version=self.installed_version(),
            billing_class=native.usage[0].billing_class if native.usage else None,
            stop_reason=outcome.cause,
            terminal_reason=native.status,
            api_error_status=summary.status_code,
            error_class=error,
            error_summary=None,
            output=output,
            output_diagnostic=None,
            usage=native.usage,
            usage_coverage=native.coverage,
            turns=summary.turns,
            denials=DenialSample(items=summary.denials, total=len(summary.denials)),
            denials_complete=True,
            unconfirmed_calls=UnconfirmedSample(items=(), total=0),
            policy_bypass=False,
        )


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.HARNESS, "pi", PiHarness, CONFIG_SCHEMA, PI_SUITE_VERSION
    )
