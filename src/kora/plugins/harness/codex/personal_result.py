import asyncio
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from pydantic import ValidationError

from kora.ir.agent_session import AgentSessionValidationError
from kora.ir.cost import PriceRevision, UsageCoverage, UsageRow
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass
from kora.ir.scalars import Digest
from kora.ir.structured_output import StructuredOutputValidationError
from kora.ir.validation_diagnosis import ValidationDiagnosis, root_object_mismatch
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION, MODEL_NAME
from kora.plugins.harness.codex.usage_events import (
    COUNTS_WITH_CACHE_WRITES,
    KNOWN_COUNTS,
)
from kora.protocols.agent_session_snapshot import (
    StructuredCandidateMissing,
    checked_structured_output,
    prepare_logical_session,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.harness import (
    DenialSample,
    Enforcement,
    NodePath,
    RunnerCause,
    SessionResult,
    UnconfirmedSample,
    UsageData,
)
from kora.protocols.identity import Identifier, Sha256
from kora.runner.session_result import FinalizationImplementation
from kora.runner.usage import UsageLedger


class PersonalResultError(Exception):
    def __init__(
        self,
        error_class: ErrorClass = ErrorClass.ARTIFACT_INVALID,
        *,
        diagnosis: ValidationDiagnosis | None = None,
    ) -> None:
        self.diagnosis = diagnosis
        super().__init__()
        self.error_class = error_class


def _turn_failure(error_class: ErrorClass | None) -> PersonalResultError:
    if (
        error_class is ErrorClass.PROVIDER_LIMITED
        or error_class is ErrorClass.CONFIG_ERROR
    ):
        return PersonalResultError(error_class)
    return PersonalResultError(ErrorClass.HARNESS_ERROR)


class CodexUsageSink:
    billing: str
    message: str

    def __init__(self) -> None:
        self.ledger = UsageLedger()

    def emit(self, kind: str, data: JsonObject) -> None:
        if kind != "usage":
            raise PersonalResultError()
        try:
            usage = UsageData.model_validate(data)
        except ValidationError:
            raise_safe(PersonalResultError())
        if usage.billing_class != self.billing or usage.message_id != self.message:
            raise PersonalResultError()
        self.ledger.observe(usage)

    def observe_dropped(self, kind: str) -> None:
        self.ledger.note_observation_gap()

    def enforcement(self) -> Enforcement:
        return Enforcement("continue", None)

    async def termination(self) -> RunnerCause:
        return await asyncio.Future[RunnerCause]()


class PersonalUsageSink(CodexUsageSink):
    tools_disabled: bool = False
    model: str | None = None
    billing = "subscription"
    message = "codex-chatgpt-turn"


@dataclass(frozen=True, slots=True, repr=False)
class PersonalResult:
    summary: JsonObject
    session: JsonObject
    source_binding_digest: str
    usage: tuple[UsageRow, ...]
    usage_coverage: UsageCoverage
    model: str


class _Source(BoundaryModel):
    attempt_id: Identifier
    node_path: NodePath
    request_digest: Digest
    model: Identifier
    source: Literal["result_text", "structured_output", "isolated_result_text"]
    summary_digest: Sha256
    session_digest: Sha256


def source_digest(
    attempt_id: str,
    node_path: str,
    request_digest: str,
    model: str,
    summary_digest: str,
    session_digest: str,
    harness: str = "codex",
    tools_disabled: bool = False,
) -> str:
    if tools_disabled and harness not in ("pi", "codex"):
        raise PersonalResultError()
    try:
        binding = _Source(
            attempt_id=attempt_id,
            node_path=node_path,
            request_digest=request_digest,
            model=model,
            source="isolated_result_text"
            if tools_disabled
            else ("structured_output" if harness == "claude" else "result_text"),
            summary_digest=summary_digest,
            session_digest=session_digest,
        )
    except ValidationError:
        raise_safe(PersonalResultError())
    if MODEL_NAME.fullmatch(binding.model) is None:
        raise PersonalResultError()
    return sha256(canonical_bytes(binding.model_dump(mode="json"))).hexdigest()


def _usage(
    turn: ChatGPTTurn, ledger: UsageLedger, billing: str
) -> tuple[UsageRow, ...]:
    counts = turn.tokens
    rows = ledger.rows()
    if counts is None:
        if ledger.latest is not None:
            raise PersonalResultError()
        return ()
    if len(rows) != 1:
        raise PersonalResultError()
    row = rows[0]
    if (
        row.model != turn.model
        or row.billing_class != billing
        or row.reported_usd is not None
        or row.known_token_fields
        != (
            KNOWN_COUNTS
            if counts.cache_creation_tokens is None
            else COUNTS_WITH_CACHE_WRITES
        )
        or row.input_tokens != (counts.input_tokens or 0)
        or row.cached_input_tokens != counts.cached_input_tokens
        or row.cache_creation_tokens != (counts.cache_creation_tokens or 0)
        or row.output_tokens != counts.output_tokens
        or row.reasoning_tokens != counts.reasoning_tokens
    ):
        raise PersonalResultError()
    return rows


def prepare_personal_result(
    turn: ChatGPTTurn,
    ledger: UsageLedger,
    *,
    attempt_id: str,
    node_path: str,
    worker_id: str,
    price: PriceRevision,
    duration_ms: int,
    request_digest: str,
    billing: Literal["subscription", "api_key"] = "subscription",
) -> PersonalResult:
    result = personal_session(turn, ledger, billing)
    return prepare_agent_artifacts(
        result,
        model=turn.model,
        price=price,
        worker_id=worker_id,
        attempt_id=attempt_id,
        node_path=node_path,
        duration_ms=duration_ms,
        request_digest=request_digest,
        tools_disabled=turn.tools_disabled,
    )


def personal_session(
    turn: ChatGPTTurn, ledger: UsageLedger, billing: Literal["subscription", "api_key"]
) -> SessionResult:
    terminal = turn.result
    if terminal.data.subtype == "codex_failed" and terminal.data.is_error:
        raise _turn_failure(terminal.failure_class)
    if terminal.data.subtype == "codex_interrupted":
        raise PersonalResultError(ErrorClass.HARNESS_ERROR)
    if (
        terminal.data.subtype != "codex_completed"
        or terminal.data.is_error
        or terminal.output is None
    ):
        raise PersonalResultError(diagnosis=terminal.diagnosis)
    if turn.usage_gap:
        ledger.note_observation_gap()
    try:
        implementation = FinalizationImplementation(name="codex", version=CODEX_VERSION)
        return SessionResult(
            harness=implementation.name,
            installed_version=implementation.version,
            session_id=None,
            billing_class=billing,
            stop_reason="completed",
            terminal_reason=terminal.data.terminal_reason,
            api_error_status=terminal.http_status,
            error_class=terminal.failure_class,
            error_summary=None,
            output=terminal.output,
            output_diagnostic=terminal.output_diagnostic,
            usage=_usage(turn, ledger, billing),
            usage_coverage=ledger.coverage(result_seen=True),
            turns=1,
            denials=DenialSample(items=(), total=0),
            denials_complete=True,
            unconfirmed_calls=UnconfirmedSample(items=(), total=0),
            policy_bypass=False,
        )
    except ValidationError:
        raise_safe(PersonalResultError())


def prepare_agent_artifacts(
    result: SessionResult,
    *,
    model: str,
    price: PriceRevision,
    worker_id: str,
    attempt_id: str,
    node_path: str,
    duration_ms: int,
    request_digest: str,
    image_digest: str | None = None,
    tools_disabled: bool = False,
) -> PersonalResult:
    if tools_disabled and (result.turns != 1 or result.billing_class != "subscription"):
        raise PersonalResultError()
    if result.stop_reason == "failed":
        raise _turn_failure(result.error_class)
    if result.stop_reason != "completed" or result.error_class is not None:
        raise PersonalResultError(ErrorClass.HARNESS_ERROR)
    try:
        output = checked_structured_output(result)
        summary = output.value
        if not isinstance(summary, dict):
            raise PersonalResultError(diagnosis=root_object_mismatch(summary))
        session = prepare_logical_session(
            result,
            price,
            harness=result.harness,
            worker_id=worker_id,
            image_digest=image_digest,
            duration_ms=duration_ms,
            capture="unavailable",
        )
        digest = source_digest(
            attempt_id=attempt_id,
            node_path=node_path,
            request_digest=request_digest,
            model=model,
            summary_digest=sha256(output.canonical_bytes()).hexdigest(),
            session_digest=sha256(session.canonical_bytes()).hexdigest(),
            harness=result.harness,
            tools_disabled=tools_disabled,
        )
        return PersonalResult(
            summary,
            session.value,
            digest,
            result.usage,
            result.usage_coverage,
            model,
        )
    except StructuredCandidateMissing as error:
        raise_safe(PersonalResultError(diagnosis=error.diagnosis))
    except (
        AgentSessionValidationError,
        StructuredOutputValidationError,
        ValidationError,
    ):
        raise_safe(PersonalResultError())
