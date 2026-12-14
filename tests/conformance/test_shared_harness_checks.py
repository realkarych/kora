import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
from functools import partial
from typing import Literal

import pytest

from kora.conformance import harness as checks
from kora.conformance.capture import Capture, captured
from kora.conformance.common import (
    CONFORMANCE_COMPONENT,
    check_capabilities_are_frozen_and_consistent,
    check_config_schema_is_an_object_schema,
    check_failure_is_a_bounded_protocol_error,
    check_provider_logs_through_its_context,
    context_for,
    utc_now,
)
from kora.conformance.harness import kora_capture as kora_capture
from kora.ir import ErrorClass
from kora.ir.json import JsonObject, JsonValue
from kora.observability import LoggingSettings
from kora.plugins.harness.fake import FakeHarness, ListedScript
from kora.plugins.harness.fake.script import EventStep, Step
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import (
    EventSink,
    HarnessAdapter,
    LaunchContext,
    SessionInputs,
    SessionResult,
    SessionSpec,
)
from kora.protocols.policy import PolicyClient
from kora.protocols.vcs import WorkspaceTarget
from tests.conformance.loop_bound import LoopBoundWorker
from tests.conformance.test_shared_secrets_checks import assert_capture_released
from tests.plugins.harness.fake.fake_support import (
    CASES,
    DENIED_TOOL,
    result,
    scope,
    scripted,
    tool_call,
    turn,
)

MARKER: str = "harness-shared-input-marker"
CONFIGURATION: JsonObject = {"session": {"prefix": "configured"}}


class LoopBoundScript(LoopBoundWorker):
    def __init__(self, phase: str = "run", ending: str = "success") -> None:
        self.start_loop_worker()
        self.script = CASES[checks.HarnessCase.TOOL_CALLS]
        self.header = self.script.header
        self.entered = asyncio.Event()
        self.phase = phase
        self.ending = ending
        self.prefix = ""
        self.active = 0
        self.prepared = 0
        self.started = 0
        self.finished = 0

    async def advance(self, phase: str) -> None:
        await self.pass_through()
        if phase == self.phase:
            self.entered.set()
            if self.ending == "failure":
                raise KoraProtocolError(
                    "exercise_failed", "the exercise failed", False, {}
                )
            if self.ending == "unexpected":
                raise RuntimeError("unexpected exercise failure")
            if self.ending == "cancel":
                await self.loop.create_future()

    async def select(self, script: ListedScript) -> None:
        await self.advance("prepare")
        self.script = script
        self.header = script.header
        self.prepared += 1

    async def steps(self) -> AsyncGenerator[Step]:
        self.started += 1
        self.active += 1
        try:
            await self.advance("run")
            async with aclosing(self.script.steps()) as steps:
                async for step in steps:
                    if isinstance(step, EventStep) and step.event == "turn":
                        data = {
                            **step.data,
                            "message_id": self.prefix + str(step.data["message_id"]),
                        }
                        yield step.model_copy(update={"data": data})
                    else:
                        yield step
        finally:
            self.active -= 1
            self.finished += 1


class ConfiguredHarness(FakeHarness):
    config_schema: JsonObject = {"type": "object"}

    def __init__(self, source: LoopBoundScript, context: ProtocolContext) -> None:
        super().__init__(source, scope(), context)
        self.script_source = source
        self.configurations: list[JsonObject] = []

    def build_session_spec(
        self,
        config: JsonObject,
        workspace: WorkspaceTarget,
        feedback: None,
        *,
        inputs: SessionInputs,
    ) -> SessionSpec:
        self.configurations.append(deepcopy(config))
        return (
            super()
            .build_session_spec(config, workspace, feedback, inputs=inputs)
            .model_copy(update={"options": deepcopy(config)})
        )

    async def run(
        self,
        spec: SessionSpec,
        policy: PolicyClient,
        sink: EventSink,
        launches: LaunchContext,
    ) -> SessionResult:
        session = spec.options.get("session", {})
        assert isinstance(session, dict)
        prefix = session.get("prefix", "")
        assert isinstance(prefix, str)
        self.script_source.prefix = prefix
        return await super().run(spec, policy, sink, launches)


async def prepare_case(
    provider: HarnessAdapter,
    configuration: JsonObject,
    case: checks.HarnessCase,
    context: ProtocolContext,
) -> None:
    assert isinstance(provider, ConfiguredHarness)
    assert provider.ctx is context
    session = configuration.get("session")
    if isinstance(session, dict):
        session["prefix"] = "preparation-must-not-change-the-session"
    await provider.script_source.select(CASES[case])


async def failing_input(
    provider: HarnessAdapter,
    configuration: JsonObject,
    context: ProtocolContext,
    marker: str,
) -> object:
    assert isinstance(provider, ConfiguredHarness)
    assert provider.ctx is context
    await provider.script_source.select(scripted([turn("failure", marker)]))
    return await checks.HarnessHost().hosted(provider, DENIED_TOOL, None, configuration)


async def configuration_effect(
    provider: HarnessAdapter, configuration: JsonObject, context: ProtocolContext
) -> None:
    run = await checks.run_harness_case(
        checks.HarnessHost(),
        provider,
        configuration,
        context,
        INPUTS,
        checks.HarnessCase.NO_USAGE,
    )

    assert any(
        event.kind == "turn" and event.data.message_id == "configuredm1"
        for event in run.events
    )


INPUTS: checks.HarnessConformanceInputs = checks.HarnessConformanceInputs(
    failing_input, prepare_case, DENIED_TOOL, configuration_effect
)


async def exercise_harness(captures: list[Capture]) -> ConfiguredHarness:
    source = LoopBoundScript()
    try:
        with captured(
            CONFORMANCE_COMPONENT, LoggingSettings(), "harness-shared", utc_now
        ) as capture:
            captures.append(capture)
            context = replace(context_for(capture), namespace_id="harness-shared")
            provider = ConfiguredHarness(source, context)
            host = checks.HarnessHost()
            runs: dict[checks.HarnessCase, checks.HostedRun] = {}
            check_capabilities_are_frozen_and_consistent(provider)
            check_config_schema_is_an_object_schema(provider)
            for case in CASES:
                runs[case] = await checks.run_harness_case(
                    host,
                    provider,
                    CONFIGURATION,
                    context,
                    INPUTS,
                    case,
                    checks.MAX_EVENTS
                    if case is checks.HarnessCase.MAX_EVENTS
                    else None,
                )
            checks.check_harness_events_are_normalised(
                runs[checks.HarnessCase.TOOL_CALLS]
            )
            checks.check_harness_policy_precedes_every_tool_call(
                runs[checks.HarnessCase.TOOL_CALLS]
            )
            checks.check_harness_max_events_denies_at_exact_count(
                runs[checks.HarnessCase.MAX_EVENTS]
            )
            checks.check_harness_usage_completeness(
                runs[checks.HarnessCase.USAGE].usage_observation(),
                runs[checks.HarnessCase.NO_USAGE].usage_observation(),
            )
            checks.check_harness_structured_output_and_fallbacks(
                runs[checks.HarnessCase.STRUCTURED_OUTPUT],
                runs[checks.HarnessCase.RESULT_TEXT],
            )
            await INPUTS.configuration_effect(provider, CONFIGURATION, context)
            empty = await checks.run_harness_case(
                host, provider, {}, context, INPUTS, checks.HarnessCase.NO_USAGE
            )
            assert any(
                event.kind == "turn" and event.data.message_id == "m1"
                for event in empty.events
            )
            failure = partial(INPUTS.failure, provider, CONFIGURATION)
            await check_failure_is_a_bounded_protocol_error(failure, context, MARKER)
            await check_provider_logs_through_its_context(
                failure, capture, context, MARKER
            )
    finally:
        await source.close()
    return provider


def test_shared_harness_checks_keep_exact_provider_and_configuration() -> None:
    captures: list[Capture] = []
    with asyncio.Runner() as runner:
        expected_loop = runner.get_loop()

        provider = runner.run(exercise_harness(captures))

        assert not asyncio.all_tasks(expected_loop)
        assert (
            provider.script_source.loop
            is provider.script_source.cleanup_loop
            is expected_loop
        )
    assert provider.configurations == [CONFIGURATION] * 7 + [{}] + [CONFIGURATION] * 2
    assert CONFIGURATION == {"session": {"prefix": "configured"}}
    assert provider.script_source.started == provider.script_source.finished == 10
    assert provider.script_source.active == 0
    failing_step = provider.script_source.script.listed[0]
    assert isinstance(failing_step, EventStep)
    assert failing_step.data["text"] == MARKER
    assert provider.script_source.worker.done()
    assert provider.script_source.queue.empty()
    assert_capture_released(captures[0])


async def exercise_ending(
    phase: str, ending: str, captures: list[Capture], sources: list[LoopBoundScript]
) -> None:
    source = LoopBoundScript(phase, ending)
    sources.append(source)
    try:
        with captured(
            CONFORMANCE_COMPONENT, LoggingSettings(), "harness-ending", utc_now
        ) as capture:
            captures.append(capture)
            context = context_for(capture)
            provider = ConfiguredHarness(source, context)
            async with asyncio.timeout(5):
                operation = asyncio.create_task(
                    checks.run_harness_case(
                        checks.HarnessHost(),
                        provider,
                        CONFIGURATION,
                        context,
                        INPUTS,
                        checks.HarnessCase.TOOL_CALLS,
                    )
                )
                try:
                    if ending == "cancel":
                        await source.entered.wait()
                        operation.cancel()
                    await operation
                finally:
                    if not operation.done():
                        operation.cancel()
                        await asyncio.gather(operation, return_exceptions=True)
    finally:
        await source.close()


@pytest.mark.parametrize(
    ("phase", "ending"),
    [
        ("prepare", "failure"),
        ("prepare", "cancel"),
        ("prepare", "unexpected"),
        ("run", "failure"),
        ("run", "cancel"),
        ("run", "unexpected"),
    ],
)
def test_shared_harness_checks_release_every_ending(phase: str, ending: str) -> None:
    captures: list[Capture] = []
    sources: list[LoopBoundScript] = []
    with asyncio.Runner() as runner:
        operation = exercise_ending(phase, ending, captures, sources)

        if ending == "failure":
            with pytest.raises(KoraProtocolError, match="the exercise failed"):
                runner.run(operation)
        elif ending == "cancel":
            with pytest.raises(asyncio.CancelledError):
                runner.run(operation)
        else:
            with pytest.raises(RuntimeError, match="unexpected exercise failure"):
                runner.run(operation)

        assert not asyncio.all_tasks(runner.get_loop())
    assert len(captures) == len(sources) == 1
    source = sources[0]
    assert source.started == source.finished
    assert source.active == 0
    assert source.worker.done()
    assert source.queue.empty()
    assert source.loop is source.cleanup_loop
    if phase == "prepare":
        assert source.started == 0
    assert_capture_released(captures[0])


def denied_result(is_error: bool, capture: Capture) -> checks.HostedRun:
    provider = FakeHarness(
        CASES[checks.HarnessCase.TOOL_CALLS], scope(), context_for(capture)
    )
    run = checks.HarnessHost().run(provider, DENIED_TOOL, None)
    sink = checks.ConformanceSink(None, checks.Trace())
    sink.emit(
        "tool_result", {"tool_use_id": "two", "is_error": is_error, "truncated": False}
    )
    denied = next(event for event in run.events if event.kind == "permission_denied")
    identifier = checks.tool_use_id_of(denied)
    event = sink.events[0]
    assert event.kind == "tool_result"
    event = event.model_copy(
        update={"data": event.data.model_copy(update={"tool_use_id": identifier})}
    )
    return replace(
        run,
        events=(*run.events, event),
        trace=(*run.trace, ("tool_result", identifier)),
    )


def test_harness_policy_accepts_denied_error_result(kora_capture: Capture) -> None:
    run = denied_result(True, kora_capture)

    checks.check_harness_policy_precedes_every_tool_call(run)

    assert run.events[-1].kind == "tool_result"


def test_harness_policy_rejects_denied_success_result(kora_capture: Capture) -> None:
    run = denied_result(False, kora_capture)

    with pytest.raises(pytest.fail.Exception, match="no successful result"):
        checks.check_harness_policy_precedes_every_tool_call(run)


def result_text_candidate(value: JsonValue) -> JsonObject:
    return {"kind": "output", "source": "result_text", "value": value}


@pytest.mark.parametrize(
    ("case", "steps"),
    [
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_OBJECT,
            [turn("m1", '{"answer":true}'), result_text_candidate({"answer": True})],
            id="object",
        ),
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_NULL,
            [turn("m1", "null"), result_text_candidate(None)],
            id="present-null",
        ),
        pytest.param(
            checks.HarnessCase.EARLIER_JSON_WITHOUT_TERMINAL_TEXT,
            [turn("m1", '{"answer":true}'), turn("m2")],
            id="earlier-json-ignored",
        ),
        pytest.param(
            checks.HarnessCase.MALFORMED_TERMINAL_JSON,
            [turn("m1", '{"answer":')],
            id="malformed-final-ignored",
        ),
    ],
)
def test_harness_terminal_output_accepts_fixed_completed_scenarios(
    kora_capture: Capture, case: checks.HarnessCase, steps: list[JsonObject]
) -> None:
    provider = FakeHarness(
        scripted([*steps, result()]), scope(), context_for(kora_capture)
    )
    expected = dict(checks.TERMINAL_OUTPUT_CASES)[case]

    run = checks.HarnessHost().run(provider, DENIED_TOOL, None)
    checks.check_harness_terminal_output(run, expected)

    assert run.events[-1].kind == "result"


@pytest.mark.parametrize(
    ("case", "steps", "refusal"),
    [
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_OBJECT,
            [
                {
                    "kind": "output",
                    "source": "structured_output",
                    "value": {"answer": True},
                }
            ],
            "result-text candidate",
            id="wrong-source",
        ),
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_OBJECT,
            [result_text_candidate({"answer": False})],
            "expected JSON value",
            id="wrong-value",
        ),
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_OBJECT,
            [result_text_candidate({"answer": 1})],
            "expected JSON value",
            id="number-is-not-boolean",
        ),
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_NULL,
            [],
            "result-text candidate",
            id="missing-is-not-null",
        ),
        pytest.param(
            checks.HarnessCase.TERMINAL_JSON_OBJECT,
            [
                tool_call("StructuredOutput", "output", outcome=None),
                result_text_candidate({"answer": True}),
            ],
            "does not use an output-channel tool",
            id="output-channel-event",
        ),
        pytest.param(
            checks.HarnessCase.EARLIER_JSON_WITHOUT_TERMINAL_TEXT,
            [
                turn("m1", '{"answer":true}'),
                turn("m2"),
                result_text_candidate({"answer": True}),
            ],
            "yields no JSON candidate",
            id="earlier-json-accepted",
        ),
        pytest.param(
            checks.HarnessCase.MALFORMED_TERMINAL_JSON,
            [turn("m1", '{"answer":'), result_text_candidate({"answer": True})],
            "yields no JSON candidate",
            id="malformed-final-accepted",
        ),
    ],
)
def test_harness_terminal_output_rejects_wrong_candidates_and_channel_events(
    kora_capture: Capture,
    case: checks.HarnessCase,
    steps: list[JsonObject],
    refusal: str,
) -> None:
    provider = FakeHarness(
        scripted([*steps, result()]), scope(), context_for(kora_capture)
    )
    expected = dict(checks.TERMINAL_OUTPUT_CASES)[case]

    run = checks.HarnessHost().run(provider, DENIED_TOOL, None)

    with pytest.raises(pytest.fail.Exception, match=refusal):
        checks.check_harness_terminal_output(run, expected)


@pytest.mark.parametrize(
    ("status", "stop_reason", "error_class", "result_observed"),
    [
        pytest.param("success", "completed", None, False, id="missing-result"),
        pytest.param("error", "completed", None, True, id="error-result-event"),
        pytest.param(
            "success", "completed", ErrorClass.HARNESS_ERROR, True, id="session-error"
        ),
        pytest.param(
            "success", "cli_exit_without_result", None, True, id="premature-stop"
        ),
    ],
)
def test_harness_terminal_output_requires_observable_successful_completion(
    kora_capture: Capture,
    status: Literal["success", "error"],
    stop_reason: str,
    error_class: ErrorClass | None,
    result_observed: bool,
) -> None:
    provider = FakeHarness(
        scripted([turn("m1", '{"answer":'), result(status)]),
        scope(),
        context_for(kora_capture),
    )
    expected = dict(checks.TERMINAL_OUTPUT_CASES)[
        checks.HarnessCase.MALFORMED_TERMINAL_JSON
    ]

    completed = checks.HarnessHost().run(provider, DENIED_TOOL, None)
    run = replace(
        completed,
        result=SessionResult.model_validate(
            {
                **completed.result.model_dump(),
                "stop_reason": stop_reason,
                "error_class": error_class,
            }
        ),
        events=tuple(
            event
            for event in completed.events
            if result_observed or event.kind != "result"
        ),
    )

    with pytest.raises(pytest.fail.Exception, match="completed successfully"):
        checks.check_harness_terminal_output(run, expected)
