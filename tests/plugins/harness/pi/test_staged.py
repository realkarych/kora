from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.conformance.common import kora_capture as kora_capture
from kora.conformance.harness import (
    CONFORMANCE_PRICE_TABLE,
    ConformancePolicy,
    ConformanceSink,
    Trace,
)
from kora.ir import ErrorClass
from kora.ir.config import NodeLimits
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.json import JsonObject
from kora.plugins.harness.pi.bridge_protocol import MAX_PROMPT_BYTES
from kora.plugins.harness.pi.deployment import CONFIG_SCHEMA
from kora.plugins.harness.pi.staged import (
    PI_SUITE_VERSION,
    STAGED_REFUSED,
    PiHarness,
    PiSuiteInput,
    PiSuiteOutcome,
    PiSuiteSummary,
    provider_metadata,
)
from kora.plugins.harness.pi.usage import PiUsage
from kora.protocols.agent_session_snapshot import (
    StructuredCandidateMissing,
    checked_structured_output,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import (
    EventSink,
    EventSummary,
    Launch,
    LaunchContext,
    LaunchInputs,
    Placement,
    ResultEvent,
    RunnerOutcome,
    SessionInputs,
    prompt_digest,
)
from kora.protocols.metadata import ProtocolName
from kora.protocols.policy import PolicyClient
from kora.protocols.vcs import WorkspaceTarget

NONCE = "0123456789abcdef0123456789abcdef"
MODEL = "claude-sonnet-5-5"


def _session_inputs(max_events: int | None = None) -> SessionInputs:
    limits = NodeLimits() if max_events is None else NodeLimits(max_events=max_events)
    return SessionInputs(
        "hello",
        prompt_digest("hello"),
        CONFORMANCE_PRICE_TABLE.id,
        CONFORMANCE_PRICE_TABLE,
        limits,
    )


def _sample_usage() -> tuple[tuple[UsageRow, ...], UsageCoverage]:
    usage = PiUsage(NONCE, MODEL)
    header: JsonObject = {
        "kind": "usage",
        "response": 1,
        "model": MODEL,
        "gap": False,
        "observed_at": "2026-12-19T12:00:00.000Z",
    }
    assert usage.accept({**header, "stage": "start", "input_tokens": 10})
    assert usage.accept({**header, "stage": "delta", "output_tokens": 5})
    assert usage.accept({**header, "stage": "end"})
    return usage.snapshot(True)


def _summary(
    status: Literal["completed", "failed", "max_events"] = "completed",
    terminal: str | None = '{"ok":true}',
    *,
    with_usage: bool = False,
    status_code: int | None = None,
) -> PiSuiteSummary:
    rows, coverage = (
        _sample_usage() if with_usage else PiUsage(NONCE, MODEL).snapshot(False)
    )
    return PiSuiteSummary(
        outcome=PiSuiteOutcome(
            status=status,
            terminal=terminal,
            usage=rows,
            coverage=coverage,
        ),
        denials=(),
        turns=1,
        status_code=status_code,
    )


class _FakeDriver:
    def __init__(self, summary: PiSuiteSummary, *, configuration: bool) -> None:
        self._summary = summary
        self._configuration = configuration
        self.placements: Mapping[Placement, Path] = {}
        self.received: PiSuiteInput | None = None

    @property
    def configuration(self) -> bool:
        return self._configuration

    async def allocate(self, inputs: LaunchInputs) -> Launch:
        raise AssertionError("allocate is not used by PiHarness")

    async def run_pi(
        self, inputs: PiSuiteInput, policy: PolicyClient, sink: EventSink
    ) -> PiSuiteSummary:
        self.received = inputs
        return self._summary


class _ForeignSummary:
    pass


class _NonDriver:
    placements: Mapping[Placement, Path] = {}

    async def allocate(self, inputs: LaunchInputs) -> Launch:
        raise AssertionError("allocate is not used")


def test_pi_harness_declarations_and_provider_metadata() -> None:
    harness = PiHarness()

    capabilities = harness.capabilities()
    metadata = provider_metadata()

    assert harness.name == "pi"
    assert harness.config_schema is CONFIG_SCHEMA
    assert harness.egress_hosts == ("api.anthropic.com",)
    assert harness.tested_versions == f"=={PI_SUITE_VERSION}"
    assert harness.reserved_env == ("HOME", "TMPDIR", "PI_OFFLINE", "NODE_OPTIONS")
    assert harness.installed_version() == PI_SUITE_VERSION
    assert harness.check_config({"system_prompt_append": "note"}) == []
    assert capabilities.resume is False
    assert capabilities.reports_usage_per_turn is False
    assert capabilities.policy_coverage == frozenset()
    assert metadata.protocol is ProtocolName.HARNESS
    assert metadata.name == "pi"
    assert metadata.implementation is PiHarness
    assert metadata.config_schema == CONFIG_SCHEMA
    assert metadata.version == PI_SUITE_VERSION


@pytest.mark.parametrize(("max_events", "expected"), [(None, None), (3, 3)])
def test_build_session_spec_preserves_inputs_and_append(
    max_events: int | None, expected: int | None
) -> None:
    harness = PiHarness()
    workspace = WorkspaceTarget(root="/workspace", host_path=None)
    inputs = _session_inputs(max_events=max_events)

    spec = harness.build_session_spec(
        {"system_prompt_append": "stay literal"}, workspace, None, inputs=inputs
    )

    assert spec.harness == "pi"
    assert spec.adapter_version == PI_SUITE_VERSION
    assert spec.prompt == "hello"
    assert spec.files == ()
    assert spec.resume_handle is None
    assert spec.price_table_id == CONFORMANCE_PRICE_TABLE.id
    assert spec.options == {"append": "stay literal", "max_events": expected}


def test_suite_models_redact_sensitive_fields_and_enforce_bounds() -> None:
    prompt_canary = "private-prompt-canary"
    append_canary = "private-append-canary"
    terminal_canary = "private-terminal-canary"
    _, empty_coverage = PiUsage(NONCE, MODEL).snapshot(False)
    inputs = PiSuiteInput(prompt=prompt_canary, append=append_canary, max_events=3)
    outcome = PiSuiteOutcome(
        status="completed",
        terminal=terminal_canary,
        usage=(),
        coverage=empty_coverage,
    )

    assert prompt_canary not in repr(inputs)
    assert append_canary not in repr(inputs)
    assert terminal_canary not in repr(outcome)
    with pytest.raises(ValidationError):
        PiSuiteInput(prompt="", append=None, max_events=None)
    with pytest.raises(ValidationError):
        PiSuiteInput(prompt="a" * (MAX_PROMPT_BYTES + 1), append=None, max_events=None)
    with pytest.raises(ValidationError):
        PiSuiteInput.model_validate({"prompt": "ok", "append": None, "max_events": 4})


@pytest.mark.asyncio
async def test_run_refuses_non_pi_driver() -> None:
    harness = PiHarness()
    spec = harness.build_session_spec(
        {},
        WorkspaceTarget(root="/workspace", host_path=None),
        None,
        inputs=_session_inputs(),
    )
    trace = Trace()
    non_driver: LaunchContext = _NonDriver()

    with pytest.raises(KoraProtocolError) as refused:
        await harness.run(
            spec,
            ConformancePolicy("Write", trace),
            ConformanceSink(None, trace),
            non_driver,
        )

    assert refused.value.code == "pi_stage_unavailable"
    assert refused.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("configuration", [False, True])
async def test_run_completed_emits_result_event_and_respects_configuration_flag(
    configuration: bool,
) -> None:
    harness = PiHarness()
    spec = harness.build_session_spec(
        {"system_prompt_append": "append-text"},
        WorkspaceTarget(root="/workspace", host_path=None),
        None,
        inputs=_session_inputs(),
    )
    driver = _FakeDriver(_summary(with_usage=True), configuration=configuration)
    trace = Trace()
    sink = ConformanceSink(None, trace)

    result = await harness.run(spec, ConformancePolicy("Write", trace), sink, driver)

    assert driver.received is not None
    assert driver.received.append == ("append-text" if configuration else None)
    assert result.harness == "pi"
    assert result.stop_reason == "completed"
    assert result.terminal_reason == "completed"
    assert result.error_class is None
    assert result.billing_class == "api_key"
    assert result.output is not None
    assert result.output.source == "result_text"
    assert result.output.value == {"ok": True}
    assert len(sink.events) == 1
    assert isinstance(sink.events[0], ResultEvent)
    assert sink.events[0].data.subtype == "success"
    assert not sink.events[0].data.is_error
    assert sink.events[0].data.terminal_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "status_code", "expected_stop", "expected_error"),
    [
        ("max_events", None, "max_events", ErrorClass.EVENTS_EXHAUSTED),
        ("failed", 503, "completed", ErrorClass.HARNESS_ERROR),
    ],
    ids=["max-events", "failed"],
)
async def test_run_non_completed_skips_result_event_and_preserves_current_mapping(
    status: Literal["failed", "max_events"],
    status_code: int | None,
    expected_stop: str,
    expected_error: ErrorClass,
) -> None:
    harness = PiHarness()
    spec = harness.build_session_spec(
        {},
        WorkspaceTarget(root="/workspace", host_path=None),
        None,
        inputs=_session_inputs(),
    )
    driver = _FakeDriver(
        _summary(status=status, terminal='{"ok":true}', status_code=status_code),
        configuration=False,
    )
    trace = Trace()
    sink = ConformanceSink(None, trace)

    result = await harness.run(spec, ConformancePolicy("Write", trace), sink, driver)

    assert sink.events == []
    assert result.stop_reason == expected_stop
    assert result.terminal_reason == status
    assert result.error_class is expected_error
    assert result.api_error_status == status_code
    assert result.output is None


def test_finalise_rejects_foreign_summary() -> None:
    harness = PiHarness()
    foreign: EventSummary = _ForeignSummary()

    with pytest.raises(KoraProtocolError) as refused:
        harness.finalise(foreign, RunnerOutcome("completed", "none", None, None))

    assert refused.value.code == "pi_summary_foreign"
    assert refused.value.retryable is False


@pytest.mark.parametrize(
    ("terminal", "has_output", "expected_value"),
    [
        ('{"a":1}', True, {"a": 1}),
        ("null", True, None),
        ("", False, None),
        ("{bad json", False, None),
        ("[" * 33 + "0" + "]" * 33, False, None),
    ],
    ids=["json-object", "json-null", "empty", "invalid-json", "too-deep"],
)
def test_finalise_output_candidate_handling(
    terminal: str, has_output: bool, expected_value: object
) -> None:
    harness = PiHarness()
    summary = _summary(terminal=terminal)

    result = harness.finalise(summary, RunnerOutcome("completed", "none", None, None))

    assert (result.output is not None) is has_output
    if result.output is not None:
        assert result.output.source == "result_text"
        assert result.output.value == expected_value


def test_finalise_completed_rejected_by_checked_structured_output() -> None:
    harness = PiHarness()
    result = harness.finalise(
        _summary(status="completed", terminal='{"ok":true}'),
        RunnerOutcome("completed", "none", None, None),
    )

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)

    assert result.terminal_reason == "completed"
    assert result.output is not None
    assert result.output.source == "result_text"


def test_finalise_runner_cause_overrides_error_and_clears_output() -> None:
    harness = PiHarness()
    summary = _summary(status="completed", terminal='{"ok":true}')

    result = harness.finalise(summary, RunnerOutcome("cancel", "none", None, None))

    assert result.stop_reason == "cancel"
    assert result.terminal_reason == "completed"
    assert result.error_class is ErrorClass.CANCELLED
    assert result.output is None


def test_report_failure_emits_event_only_for_harness_error(
    kora_capture: Capture,
) -> None:
    harness = PiHarness()
    context = context_for(kora_capture)
    harness_error = harness.finalise(
        _summary(status="failed"), RunnerOutcome("completed", "none", None, None)
    )
    other_error = harness.finalise(
        _summary(status="completed"), RunnerOutcome("max_events", "none", None, None)
    )

    with pytest.raises(ValueError, match="staged_pi_failure_unproven"):
        harness.report_failure(other_error, context)
    with pytest.raises(KoraProtocolError) as refused:
        harness.report_failure(harness_error, context)
    events = [
        record
        for record in kora_capture.finish()
        if record.get("event") == STAGED_REFUSED.name
    ]

    assert refused.value.code == "pi_session_refused"
    assert refused.value.retryable is False
    assert len(events) == 1
