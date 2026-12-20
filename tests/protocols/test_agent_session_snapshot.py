import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, cast

import pytest

from kora.ir.cost import PriceRevision, UsageCoverage
from kora.ir.json import JsonObject, JsonValue
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.pi.staged import (
    PI_SUITE_VERSION,
    PiHarness,
    PiSuiteOutcome,
    PiSuiteSummary,
)
from kora.protocols.agent_session_snapshot import (
    AgentSessionSourceMismatch,
    StructuredCandidateMissing,
    checked_structured_output,
    prepare_agent_session_snapshot,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.harness import (
    AgentExecution,
    DenialSample,
    ErrorSummary,
    OutputCandidate,
    RunnerOutcome,
    SessionResult,
    SessionSpec,
    UnconfirmedCall,
    UnconfirmedSample,
)
from kora.protocols.runtime import SessionResultObservation, Workload
from tests.protocols import runtime_documents

EMPTY_COVERAGE = UsageCoverage(
    version=1,
    observation_id=None,
    observation_sequence=None,
    observed_at=None,
    completeness="unavailable",
    attribution_gap=False,
    observation_gap=False,
)

PRICE = PriceRevision.model_validate(
    {
        "id": "price-test-1",
        "namespace_id": None,
        "effective_from": "2026-01-01T00:00:00Z",
        "version": 1,
        "normalization_version": 1,
        "prices": {},
    }
)


class _EmptyRefs(BoundaryModel):
    pass


@dataclass(frozen=True)
class _Facts:
    attempt_id: str
    execution_domain_id: str
    request_digest: str
    session_spec_digest: str
    price_table_id: str
    duration_ms: int
    capture: Literal["unavailable"] = "unavailable"

    def model_dump(self, *, mode: Literal["json"]) -> dict[str, object]:
        return {
            "attempt_id": self.attempt_id,
            "execution_domain_id": self.execution_domain_id,
            "request_digest": self.request_digest,
            "session_spec_digest": self.session_spec_digest,
            "price_table_id": self.price_table_id,
            "duration_ms": self.duration_ms,
            "capture": self.capture,
        }


@dataclass(frozen=True)
class _Receipt:
    references: _EmptyRefs


@dataclass(frozen=True)
class _Read:
    observation: SessionResultObservation
    facts: _Facts
    receipt: _Receipt


def _result(
    *,
    harness: str,
    source: Literal["structured_output", "result_text"] = "result_text",
    value: JsonValue = None,
    terminal_reason: str | None = None,
) -> SessionResult:
    return SessionResult(
        harness=harness,
        session_id=None,
        installed_version=PI_SUITE_VERSION if harness == "pi" else "1.0.0",
        billing_class=None,
        stop_reason="completed",
        terminal_reason=terminal_reason,
        api_error_status=None,
        error_class=None,
        error_summary=None,
        output=OutputCandidate(source=source, value=value),
        output_diagnostic=None,
        usage=(),
        usage_coverage=EMPTY_COVERAGE,
        turns=1,
        denials=DenialSample(items=(), total=0),
        denials_complete=True,
        unconfirmed_calls=UnconfirmedSample(items=(), total=0),
        policy_bypass=False,
    )


def _digest(value: JsonObject) -> str:
    return f"sha256:{sha256(canonical_bytes(value)).hexdigest()}"


def _finalization_inputs(
    *,
    request_harness: Literal["claude", "codex", "pi"],
    result: SessionResult,
) -> tuple[_Read, Workload]:
    request = cast(
        "JsonObject",
        AgentExecution.model_validate(
            {
                "harness": request_harness,
                "node_path": "graph.node",
                "runtime_attempt": 1,
                "policy_layers": {
                    "namespace": {"allow": [], "deny": []},
                    "node": {"allow": [], "deny": []},
                },
                "output_format": True,
            }
        ).model_dump(mode="json"),
    )
    spec = SessionSpec.model_validate(
        {
            "harness": result.harness,
            "adapter_version": result.installed_version or "1.0.0",
            "options": {},
            "files": [],
            "prompt": "return json",
            "resume_handle": None,
            "price_table_id": PRICE.id,
            "price_table": PRICE.model_dump(mode="json"),
        }
    )
    request_digest = _digest(request)
    spec_digest = _digest(cast("JsonObject", spec.model_dump(mode="json")))
    workload = Workload.model_validate_json(
        json.dumps(
            runtime_documents.workload(
                attempt_id="attempt-pi-1",
                execution_domain_id="domain-1",
                execution_request=request,
                execution_request_digest=request_digest,
                session_spec=spec.model_dump(mode="json"),
            )
        )
    )
    read = _Read(
        observation=SessionResultObservation(
            kind="result",
            result=result,
            cause="completed",
            journal_complete=True,
        ),
        facts=_Facts(
            attempt_id="attempt-pi-1",
            execution_domain_id="domain-1",
            request_digest=request_digest,
            session_spec_digest=spec_digest,
            price_table_id=PRICE.id,
            duration_ms=42,
        ),
        receipt=_Receipt(references=_EmptyRefs()),
    )
    return read, workload


def test_checked_structured_output_accepts_pi_completed_result_text() -> None:
    harness = PiHarness()
    summary = PiSuiteSummary(
        outcome=PiSuiteOutcome(
            status="completed",
            terminal='{"ok": true}',
            usage=(),
            coverage=EMPTY_COVERAGE,
        ),
        denials=(),
        turns=1,
    )
    result = harness.finalise(summary, RunnerOutcome("completed", "none", None, None))

    output = checked_structured_output(result)

    assert result.terminal_reason == "completed"
    assert output.value == {"ok": True}


@pytest.mark.parametrize(
    "terminal_reason",
    [
        None,
        "failed",
        "error",
        "cancelled",
        "length",
        "timeout",
        "aborted",
        "max_events",
    ],
)
def test_checked_structured_output_rejects_pi_non_completed_terminal_reason(
    terminal_reason: str | None,
) -> None:
    result = _result(
        harness="pi",
        source="result_text",
        value={"ok": True},
        terminal_reason=terminal_reason,
    )

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)


@pytest.mark.parametrize(
    ("status", "cause"),
    [("failed", "completed"), ("max_events", "max_events")],
)
def test_checked_structured_output_rejects_pi_finalise_non_completed_status(
    status: Literal["failed", "max_events"],
    cause: Literal["completed", "max_events"],
) -> None:
    harness = PiHarness()
    summary = PiSuiteSummary(
        outcome=PiSuiteOutcome(
            status=status,
            terminal='{"ok": true}',
            usage=(),
            coverage=EMPTY_COVERAGE,
        ),
        denials=(),
        turns=1,
    )
    result = harness.finalise(summary, RunnerOutcome(cause, "none", None, None))

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)


@pytest.mark.parametrize(
    "terminal",
    ["", '{"ok":', "[1, 2]", '"text"', "42", "true", "null"],
)
def test_checked_structured_output_rejects_pi_malformed_or_non_object_payloads(
    terminal: str,
) -> None:
    harness = PiHarness()
    summary = PiSuiteSummary(
        outcome=PiSuiteOutcome(
            status="completed",
            terminal=terminal,
            usage=(),
            coverage=EMPTY_COVERAGE,
        ),
        denials=(),
        turns=1,
    )
    result = harness.finalise(summary, RunnerOutcome("completed", "none", None, None))

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)


def test_checked_structured_output_enforces_pi_depth_bounds() -> None:
    nested = '{"a":' * 17 + "1" + "}" * 17
    harness = PiHarness()
    summary = PiSuiteSummary(
        outcome=PiSuiteOutcome(
            status="completed",
            terminal=nested,
            usage=(),
            coverage=EMPTY_COVERAGE,
        ),
        denials=(),
        turns=1,
    )
    result = harness.finalise(summary, RunnerOutcome("completed", "none", None, None))

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)


def test_checked_structured_output_rejects_pi_structured_output_source() -> None:
    result = _result(
        harness="pi",
        source="structured_output",
        value={"ok": True},
        terminal_reason="completed",
    )

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)


@pytest.mark.parametrize(
    "overrides",
    [
        {"stop_reason": "cancelled"},
        {"error_class": ErrorClass.HARNESS_ERROR},
        {"api_error_status": 500},
        {
            "error_summary": ErrorSummary(
                source="harness",
                error_count=1,
                contract_digest="sha256:" + "a" * 64,
                code="bad_output",
            )
        },
        {"output_diagnostic": "output_invalid_json"},
        {"policy_bypass": True},
        {
            "unconfirmed_calls": UnconfirmedSample(
                items=(UnconfirmedCall(tool="bash", tool_use_id="call-1"),),
                total=1,
            )
        },
        {"output": None},
    ],
)
def test_checked_structured_output_rejects_pi_dirty_results(
    overrides: dict[str, object],
) -> None:
    base = _result(
        harness="pi",
        source="result_text",
        value={"ok": True},
        terminal_reason="completed",
    )
    result = base.model_copy(update=overrides)

    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(result)


def test_checked_structured_output_preserves_claude_contract() -> None:
    accepted = _result(
        harness="claude",
        source="structured_output",
        value={"ok": True},
        terminal_reason=None,
    )
    null_output = _result(
        harness="claude",
        source="structured_output",
        value=None,
        terminal_reason=None,
    )
    with_completed_reason = _result(
        harness="claude",
        source="structured_output",
        value={"ok": True},
        terminal_reason="completed",
    )
    with_result_text = _result(
        harness="claude",
        source="result_text",
        value={"ok": True},
        terminal_reason=None,
    )

    assert checked_structured_output(accepted).value == {"ok": True}
    assert checked_structured_output(null_output).value is None
    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(with_completed_reason)
    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(with_result_text)


def test_checked_structured_output_preserves_codex_contract() -> None:
    accepted = _result(
        harness="codex",
        source="result_text",
        value={"ok": True},
        terminal_reason=None,
    )
    with_completed_reason = _result(
        harness="codex",
        source="result_text",
        value={"ok": True},
        terminal_reason="completed",
    )
    with_structured_source = _result(
        harness="codex",
        source="structured_output",
        value={"ok": True},
        terminal_reason=None,
    )
    with_list = _result(
        harness="codex",
        source="result_text",
        value=["ok"],
        terminal_reason=None,
    )

    assert checked_structured_output(accepted).value == {"ok": True}
    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(with_completed_reason)
    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(with_structured_source)
    with pytest.raises(StructuredCandidateMissing):
        checked_structured_output(with_list)


def test_prepare_agent_session_snapshot_rejects_mismatched_pi_request_harness() -> None:
    result = _result(
        harness="pi",
        source="result_text",
        value={"ok": True},
        terminal_reason="completed",
    )
    read, workload = _finalization_inputs(request_harness="claude", result=result)

    with pytest.raises(AgentSessionSourceMismatch):
        prepare_agent_session_snapshot(
            read, workload, PRICE, worker_id="worker-1", image_digest=None
        )


def test_prepare_agent_session_snapshot_accepts_matching_pi_request_harness() -> None:
    result = _result(
        harness="pi",
        source="result_text",
        value={"ok": True},
        terminal_reason="completed",
    )
    read, workload = _finalization_inputs(request_harness="pi", result=result)

    snapshot = prepare_agent_session_snapshot(
        read, workload, PRICE, worker_id="worker-1", image_digest=None
    )

    metadata = snapshot.logical.value["metadata"]
    assert snapshot.attempt_id == "attempt-pi-1"
    assert isinstance(metadata, dict)
    assert metadata["harness"] == "pi"
