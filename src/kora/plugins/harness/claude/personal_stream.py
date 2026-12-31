import asyncio

from kora.ir.agent_workspace import MAX_PERSONAL_TURNS
from kora.ir.cost import TokenField, UsageCoverage
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.structured_json import StructuredOutputValidationError, decode_json
from kora.ir.structured_output import same_descriptor
from kora.ir.validation_diagnosis import root_object_mismatch
from kora.observability.errors import raise_safe
from kora.plugins.harness.claude.trust import REVIEWED_PLUGINS, builtin_plugins
from kora.plugins.harness.claude.usage import (
    DELTA_COUNTS,
    FINAL_FIELDS,
    MODEL_COUNTS,
    START_COUNTS,
    native_money,
    require_identifier,
    usage_counts,
)
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.personal_result import (
    CodexUsageSink,
    PersonalResultError,
    PersonalUsageSink,
)
from kora.plugins.harness.trace_capture import observe_stdout
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import (
    DenialSample,
    OutputCandidate,
    SessionResult,
    UnconfirmedSample,
    UsageData,
)
from kora.protocols.time import SystemClock

CLAUDE_VERSION = "2.1.302"
MODEL = "claude-sonnet-5-5"
_INVALID = "claude_invalid_stream"
_COUNT_FIELDS: tuple[tuple[str, TokenField], ...] = (
    *MODEL_COUNTS,
    ("thinkingTokens", "reasoning_tokens"),
)


class ClaudeUsageSink(PersonalUsageSink):
    message = "claude-subscription-turn"


def _require(condition: bool) -> None:
    if not condition:
        raise PersonalTurnError(_INVALID)


def _object(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise PersonalTurnError(_INVALID)
    return value


def _emit(
    sink: CodexUsageSink,
    counts: dict[TokenField, int],
    known: frozenset[TokenField],
    sequence: int,
    *,
    team: bool,
    model: str,
    cost: str | None = None,
    final: bool = False,
) -> None:
    clock = SystemClock().now()
    observation_id = (
        f"claude-team-{sequence}" if team else f"claude-subscription-{sequence}"
    )
    coverage = UsageCoverage(
        version=1,
        observation_id=observation_id,
        observation_sequence=sequence,
        observed_at=clock,
        completeness="complete" if final and len(known) == 5 else "partial",
        attribution_gap=False,
        observation_gap=False,
    )
    data = UsageData(
        observation_id=observation_id,
        observation_sequence=sequence,
        observed_at=clock,
        message_id="claude-team-turn" if team else ClaudeUsageSink.message,
        model=model,
        input_tokens=counts["input_tokens"],
        cached_input_tokens=counts["cached_input_tokens"],
        cache_creation_tokens=counts["cache_creation_tokens"],
        output_tokens=counts["output_tokens"],
        reasoning_tokens=counts.get("reasoning_tokens", 0),
        known_token_fields=known,
        basis="harness_list" if cost is not None else "price_table",
        reported_usd=cost,
        billing_class="api_key" if team else "subscription",
        coverage=coverage,
    )
    sink.emit("usage", parse_json_object(data.model_dump(mode="json")))


def _output(event: JsonObject, schema: JsonObject) -> OutputCandidate:
    value = event.get("structured_output")
    text = event.get("result")
    if text is not None and not isinstance(text, str):
        raise PersonalResultError()
    if text:
        try:
            parsed = decode_json(text.encode())
        except StructuredOutputValidationError as failure:
            raise_safe(PersonalResultError(diagnosis=failure.diagnosis))
        if not same_descriptor(parsed, value):
            raise PersonalResultError()
    if not isinstance(value, dict):
        raise PersonalResultError(diagnosis=root_object_mismatch(value))
    decision = validate_standard_schema(
        value,
        {
            "documents": [{"name": None, "schema": schema}],
            "constraints": [0],
            "metadata": {},
        },
        SchemaDomain.OUTPUT,
        {
            "policy": SchemaDomain.OUTPUT.value,
            "parameters": domain_limits(SchemaDomain.OUTPUT),
        },
    )
    if decision.outcome != "valid":
        raise PersonalResultError(
            diagnosis=decision.issue.diagnosis if decision.issue else None
        )
    return OutputCandidate(source="structured_output", value=value)


def _anchored_login_required(value: JsonValue) -> bool:
    if not isinstance(value, str):
        return False
    return (
        value.strip()
        .casefold()
        .startswith(
            (
                "not logged in",
                "please run /login",
                "invalid api key",
                "oauth token has expired",
            )
        )
    )


def _login_required(value: JsonValue) -> bool:
    if not isinstance(value, str):
        return False
    folded = value.strip().casefold()
    return _anchored_login_required(folded) or "please run /login" in folded


class _Stream:
    def __init__(
        self,
        workspace: AgentWorkspace,
        sink: CodexUsageSink,
        *,
        team: bool,
        read_only: bool,
    ) -> None:
        self.team = team
        self.read_only = read_only
        self.workspace = workspace
        self.sink = sink
        self.session: str | None = None
        self.tools: set[str] = set()
        self.calls: set[str] = set()
        self.pending: set[str] = set()
        self.messages: set[str] = set()
        self.awaiting_api_error = False
        self.login_required = False
        self.totals: dict[TokenField, int] = {}
        self.known = FINAL_FIELDS

    def start(self, event: JsonObject) -> None:
        tools = event.get("tools")
        if self.team:
            plugins = builtin_plugins(event.get("plugins"))
            _require(
                event.get("claude_code_version") == CLAUDE_VERSION
                and event.get("model") == MODEL
                and plugins is not None
                and set(plugins) <= REVIEWED_PLUGINS
            )
        else:
            require_identifier(event.get("model"))
        servers = event.get("mcp_servers")
        _require(
            self.session is None
            and event.get("apiKeySource")
            == ("ANTHROPIC_API_KEY" if self.team else "none")
            and event.get("permissionMode")
            == ("dontAsk" if self.read_only else "bypassPermissions")
            and event.get("cwd") == str(self.workspace.root)
        )
        if not isinstance(tools, list) or not isinstance(servers, list):
            raise PersonalTurnError(_INVALID)
        for server in servers:
            _require(self.workspace.mcp and _object(server).get("source") == "dynamic")
        self.tools = {require_identifier(tool) for tool in tools}
        if self.read_only:
            _require(not self.workspace.mcp and tools == ["StructuredOutput"])
        else:
            _require(
                {
                    "Read",
                    "Write",
                    "Edit",
                    "Bash",
                    "WebFetch",
                    "WebSearch",
                    "StructuredOutput",
                }
                <= self.tools
                and (
                    self.workspace.mcp
                    or not any(name.startswith("mcp__") for name in self.tools)
                )
            )
        self.session = require_identifier(event.get("session_id"))

    def message(self, event: JsonObject) -> None:
        message = _object(event.get("message"))
        role = event["type"]
        _require(message.get("role") == role)
        synthetic = role == "assistant" and message.get("model") == "<synthetic>"
        authentication = (
            not self.team
            and role == "assistant"
            and event.get("error") in ("authentication_failed", "authentication_error")
        )
        if role == "assistant" and not (synthetic or authentication):
            model = require_identifier(message.get("model"))
            _require((not self.team or model == MODEL) and event.get("error") is None)
            identity = require_identifier(message.get("id"))
            if identity not in self.messages:
                self.messages.add(identity)
                _require(len(self.messages) <= MAX_PERSONAL_TURNS)
                counts, known = usage_counts(
                    message.get("usage"), START_COUNTS + DELTA_COUNTS[:1]
                )
                self.known &= known
                for key, count in counts.items():
                    self.totals[key] = self.totals.get(key, 0) + count
                if any(self.totals.values()):
                    _emit(
                        self.sink,
                        self.totals,
                        self.known,
                        len(self.messages),
                        team=self.team,
                        model=model,
                    )
        blocks = message.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise PersonalTurnError(_INVALID)
        if synthetic or authentication:
            _require(not self.pending)
            self.login_required = authentication
            for item in blocks:
                block = _object(item)
                _require(
                    block.get("type") == "text" and isinstance(block.get("text"), str)
                )
                if _login_required(block.get("text")):
                    self.login_required = True
            self.awaiting_api_error = True
            return
        for item in blocks:
            block = _object(item)
            kind = block.get("type")
            if role == "user":
                key = require_identifier(block.get("tool_use_id"))
                _require(kind == "tool_result" and key in self.pending)
                self.pending.remove(key)
            elif kind == "tool_use":
                key = require_identifier(block.get("id"))
                name = require_identifier(block.get("name"))
                _require(
                    key not in self.calls
                    and len(self.calls) < 2048
                    and isinstance(block.get("input"), dict)
                )
                _require(
                    name in self.tools or (name == "Agent" and "Task" in self.tools)
                )
                self.calls.add(key)
                self.pending.add(key)
            else:
                _require(kind in ("thinking", "redacted_thinking", "text"))

    def result(self, event: JsonObject, schema: JsonObject) -> SessionResult:
        status = event.get("api_error_status")
        api_error = (
            self.awaiting_api_error
            or event.get("terminal_reason") == "api_error"
            or (type(status) is int and 400 <= status <= 599)
        )
        pre_turn_refusal = (
            not self.messages
            and not self.pending
            and event.get("modelUsage") == {}
            and _anchored_login_required(event.get("result"))
        )
        if (
            not self.team
            and event.get("is_error") is True
            and (
                self.login_required
                or (type(status) is int and status == 401)
                or pre_turn_refusal
                or (api_error and _login_required(event.get("result")))
            )
        ):
            raise PersonalTurnError("claude_authentication_failed")
        if self.awaiting_api_error:
            _require(
                event.get("is_error") is True
                and (
                    event.get("terminal_reason") == "api_error"
                    or (type(status) is int and 400 <= status <= 599)
                )
            )
            raise PersonalTurnError("claude_api_error")
        rows = _object(event.get("modelUsage"))
        _require(len(rows) == 1)
        model = require_identifier(next(iter(rows)))
        _require(not self.team or model == MODEL)
        if isinstance(self.sink, PersonalUsageSink):
            self.sink.model = model
        entry = _object(rows[model])
        _require(entry.get("provider", "firstParty") == "firstParty")
        counts, known = usage_counts(entry, _COUNT_FIELDS)
        _require(
            FINAL_FIELDS <= known
            and all(counts[k] >= n for k, n in self.totals.items())
        )
        amount = entry.get("costUSD", event.get("total_cost_usd"))
        cost = native_money(amount) if amount is not None else None
        if entry.get("costBasis") != "list":
            cost = None
        if any(counts.values()):
            _emit(
                self.sink,
                counts,
                known,
                len(self.messages) + 1,
                team=self.team,
                model=model,
                cost=cost,
                final=True,
            )
        else:
            self.sink.observe_dropped("usage")
        turns = event.get("num_turns")
        if type(turns) is not int or not 1 <= turns <= MAX_PERSONAL_TURNS:
            raise PersonalTurnError(_INVALID)
        _require(bool(self.messages) and not self.pending)
        if event.get("subtype") == "error_max_structured_output_retries":
            raise PersonalResultError()
        _require(
            event.get("subtype") == "success"
            and event.get("is_error") is False
            and event.get("terminal_reason") == "completed"
            and event.get("api_error_status") is None
            and event.get("permission_denials") == []
            and not event.get("errors")
        )
        try:
            output = _output(event, schema)
        except PersonalResultError:
            if not (self.team and self.read_only):
                raise
            output = None
        return SessionResult(
            harness="claude",
            session_id=self.session,
            installed_version=CLAUDE_VERSION,
            billing_class="api_key" if self.team else "subscription",
            stop_reason="completed",
            terminal_reason=None,
            api_error_status=None,
            error_class=None,
            error_summary=None,
            output=output,
            output_diagnostic="output_invalid" if output is None else None,
            usage=self.sink.ledger.rows(),
            usage_coverage=self.sink.ledger.coverage(result_seen=True),
            turns=turns,
            denials=DenialSample(items=(), total=0),
            denials_complete=True,
            unconfirmed_calls=UnconfirmedSample(items=(), total=0),
            policy_bypass=False,
        )


async def read_claude_turn(
    reader: asyncio.StreamReader,
    sink: CodexUsageSink,
    output_schema: JsonObject,
    workspace: AgentWorkspace,
    *,
    team: bool = False,
    read_only: bool = False,
) -> SessionResult:
    stream = _Stream(workspace, sink, team=team, read_only=read_only)
    remaining = 16 * 1024 * 1024
    try:
        for _ in range(16384):
            line = await reader.readline()
            remaining -= len(line)
            _require(remaining >= 0 and line.endswith(b"\n"))
            if (
                not team
                and stream.session is None
                and len(line) <= 4096
                and _anchored_login_required(line.decode("utf-8", errors="replace"))
            ):
                _require(await reader.read(1) == b"")
                raise PersonalTurnError("claude_authentication_failed")
            event = _object(decode_json(line, max_bytes=FRAME_BYTES))
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "ui_invalidate":
                continue
            if kind == "system" and event.get("subtype") == "init":
                stream.start(event)
                continue
            _require(
                stream.session is not None and event.get("session_id") == stream.session
            )
            _require(not stream.awaiting_api_error or kind == "result")
            if kind == "result":
                _require(await reader.read(1) == b"")
                if not stream.awaiting_api_error and (
                    team or event.get("is_error") is False
                ):
                    observe_stdout(line)
                return stream.result(event, output_schema)
            if kind in ("assistant", "user"):
                stream.message(event)
                if not stream.awaiting_api_error:
                    observe_stdout(line)
            else:
                _require(
                    kind in ("rate_limit_event", "tool_progress", "system")
                    and event.get("subtype") != "api_retry"
                )
    except (OSError, ValueError, KoraProtocolError, StructuredOutputValidationError):
        raise_safe(PersonalTurnError(_INVALID))
    raise PersonalTurnError(_INVALID)
