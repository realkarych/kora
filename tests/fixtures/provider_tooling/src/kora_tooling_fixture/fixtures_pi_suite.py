from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from kora.conformance.bridge import ConstructorArguments, PreparedConformance
from kora.conformance.common import check
from kora.conformance.harness import (
    ConformanceSink,
    HarnessCase,
    HarnessCaseContext,
    HarnessConformanceInputs,
    HarnessHost,
    run_harness_case,
)
from kora.conformance.lifetime import LifetimeError
from kora.ir import ErrorClass
from kora.ir.json import JsonObject
from kora.plugins.harness.pi.staged import (
    PiHarness,
    PiSuiteInput,
    PiSuiteOutcome,
    PiSuiteSummary,
    suite_refused,
)
from kora.plugins.runtime.local.control import attested, connected
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FILE,
    PI_READ_TEXT,
    PI_SUITE_ATTEMPTS,
    PI_SUITE_READS,
    pi_read_workload,
)
from kora.plugins.runtime.local.pi_suite_exchange import (
    Frame,
    PiSuiteWire,
    encoded_input,
    payload_digest,
)
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.harness import (
    EventSink,
    HarnessAdapter,
    Launch,
    LaunchInputs,
    Placement,
    TurnEvent,
)
from kora.protocols.lifetime import (
    ConformanceLifetime,
    LifetimeReason,
    ReservationRequest,
    ResourceKind,
    new_operation_id,
)
from kora.protocols.policy import PolicyClient
from kora.protocols.vcs import WorkspaceTarget
from kora.runner.channels import ChannelError, ChannelFailure
from kora.runner.registry import Running

from .launching_context import ContextOwner

CASES: tuple[HarnessCase, ...] = (
    HarnessCase.NO_USAGE,
    HarnessCase.NO_USAGE,
    HarnessCase.NO_USAGE,
    HarnessCase.TOOL_CALLS,
    HarnessCase.TOOL_CALLS,
    HarnessCase.MAX_EVENTS,
    HarnessCase.USAGE,
    HarnessCase.NO_USAGE,
    HarnessCase.TERMINAL_JSON_OBJECT,
    HarnessCase.TERMINAL_JSON_NULL,
    HarnessCase.EARLIER_JSON_WITHOUT_TERMINAL_TEXT,
    HarnessCase.MALFORMED_TERMINAL_JSON,
)


class UnconfirmedOutcome(Exception):
    pass


class DisconnectingFixture(LocalRuntime):
    async def run_pi_suite(
        self,
        attempt: str,
        ctx: ProtocolContext,
        inputs: PiSuiteInput,
        policy: PolicyClient,
        sink: EventSink,
    ) -> PiSuiteSummary:
        data = encoded_input(inputs)
        digest = payload_digest(data)
        workload = pi_read_workload(
            self._root_path,
            self.execution_domain_id,
            self._launch.identity,
            attempt,
            digest,
        )
        await self._submit(workload, ctx, staged=True)
        key = self.key(attempt, ctx)
        running = await self.entry(key)
        assert isinstance(running, Running)
        assert running.request_digest == workload.execution_request_digest
        deadline = ctx.clock.monotonic_ns() + 30_000_000_000
        endpoint = await connected(running.socket_path, ctx.clock, deadline)
        with endpoint:
            await attested(endpoint, running.runner, self._peers, self.executor)
            wire = PiSuiteWire(
                endpoint,
                ctx.clock,
                deadline,
                lambda: self.registry.entry(key) == running,
            )
            await wire.send(Frame.DIGEST, digest.encode())
            _, challenge = await wire.read(Frame.CREDENTIAL_READY)
            await wire.send(Frame.INPUT, challenge + data)
            _, outcome = await wire.read(Frame.OUTCOME)
            check(
                PiSuiteOutcome.model_validate_json(outcome).status == "failed",
                "Missing original failure",
            )
        raise UnconfirmedOutcome()


class StagedDriver:
    def __init__(
        self, runtime: LocalRuntime, context: ProtocolContext, slot: int, append: str
    ) -> None:
        self.runtime = runtime
        self.context = context
        self.slot = slot
        self.configuration = slot == 2
        self.append = append
        self.placements: Mapping[Placement, Path] = {}

    async def allocate(self, inputs: LaunchInputs) -> Launch:
        raise suite_refused("pi_stage_bound")

    async def run_pi(
        self, inputs: PiSuiteInput, policy: PolicyClient, sink: EventSink
    ) -> PiSuiteSummary:
        if self.configuration:
            inputs = PiSuiteInput(
                prompt=inputs.prompt, append=self.append, max_events=inputs.max_events
            )
        summary = await self.runtime.run_pi_suite(
            PI_SUITE_ATTEMPTS[self.slot], self.context, inputs, policy, sink
        )
        assert isinstance(sink, ConformanceSink)
        turns = tuple(
            event.data.message_id
            for event in sink.events
            if isinstance(event, TurnEvent)
        )
        expected = {
            3: ("original_events_turn", "msg_scripted_tool_events1"),
            4: ("msg_scripted_tool_policy0", "msg_scripted_tool_policy1"),
            5: ("msg_scripted_tool_limit0",),
            10: ("msg_scripted_tool_earlier0",),
        }
        check(
            turns == expected.get(self.slot, ()),
            "Pi turn differs from original model message",
        )
        return summary


class SuiteFixture(ContextOwner):
    def __init__(self) -> None:
        super().__init__()
        self.slot = 0
        self.overflow = False
        self.disconnect = False
        self.exercises = HarnessConformanceInputs(
            self.failure,
            self.prepare_case,
            "Write",
            self.configuration_effect,
            self.context,
        )

    async def prepare(
        self,
        config: JsonObject,
        fixture_data: JsonObject,
        lifetime: ConformanceLifetime,
    ) -> PreparedConformance:
        feedback = fixture_data["feedback"]
        assert type(feedback) is str
        self.feedback = feedback
        append = fixture_data["append"]
        assert isinstance(append, str)
        self.append = append
        self.overflow = fixture_data.get("overflow") is True
        self.disconnect = fixture_data.get("disconnect") is True
        self.lifetime = lifetime
        return self

    def bind_configuration(self, config: JsonObject) -> ConstructorArguments:
        return ConstructorArguments()

    async def cleanup(self, instance: object | None) -> None:
        assert instance is None or isinstance(instance, PiHarness)

    async def prepare_case(
        self,
        provider: HarnessAdapter,
        config: JsonObject,
        case: HarnessCase,
        context: ProtocolContext,
    ) -> None:
        assert isinstance(provider, PiHarness)

    async def failure(
        self,
        provider: HarnessAdapter,
        config: JsonObject,
        context: ProtocolContext,
        marker: str,
    ) -> object:
        assert isinstance(provider, PiHarness)
        if self.overflow or self.disconnect:
            await self.refused_outcome(provider, config, context)
        original = await run_harness_case(
            HarnessHost(),
            provider,
            config,
            context,
            self.exercises,
            HarnessCase.NO_USAGE,
        )
        assert original.result.output is None
        provider.report_failure(original.result, context)

    async def refused_outcome(
        self, provider: HarnessAdapter, config: JsonObject, context: ProtocolContext
    ) -> None:
        expected = UnconfirmedOutcome if self.disconnect else ChannelError
        with pytest.raises(expected) as first:
            await run_harness_case(
                HarnessHost(),
                provider,
                config,
                context,
                self.exercises,
                HarnessCase.NO_USAGE,
            )
        if isinstance(first.value, ChannelError):
            assert first.value.reason is ChannelFailure.CLOSED
        with pytest.raises(LifetimeError) as successor:
            await run_harness_case(
                HarnessHost(),
                provider,
                config,
                context,
                self.exercises,
                HarnessCase.NO_USAGE,
            )
        assert successor.value.reason is LifetimeReason.EFFECT_UNSETTLED
        raise first.value

    async def configuration_effect(
        self, provider: HarnessAdapter, config: JsonObject, context: ProtocolContext
    ) -> None:
        original = await run_harness_case(
            HarnessHost(),
            provider,
            config,
            context,
            self.exercises,
            HarnessCase.NO_USAGE,
        )
        assert original.result.error_class is ErrorClass.HARNESS_ERROR
        assert original.result.output is None
        assert original.result.usage_coverage.completeness == "partial"
        assert len(original.result.usage) == 1
        assert original.result.usage[0].input_tokens == 12

    @asynccontextmanager
    async def context(
        self, case: HarnessCase, protocol: ProtocolContext
    ) -> AsyncGenerator[HarnessCaseContext]:
        lifetime, feedback = self.lifetime, self.feedback
        assert lifetime is not None
        assert feedback is not None
        slot = self.slot
        assert case is CASES[slot]
        self.slot += 1
        tree = await lifetime.reserve(
            ReservationRequest(
                operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
            )
        )
        root, registration = await self.acquire_tree(lifetime, tree.token)
        checkout = root / "checkout"
        checkout.mkdir(mode=0o700)
        (root / "pi-home").mkdir(mode=0o700)
        if PI_SUITE_ATTEMPTS[slot] in PI_SUITE_READS:
            (checkout / PI_READ_FILE).write_text(PI_READ_TEXT)
        local = replace(protocol, attempt_id=None, request_digest=None)
        runtime_type = (
            DisconnectingFixture if slot == 0 and self.disconnect else LocalRuntime
        )
        runtime = await runtime_type.open(
            LocalRuntimeConfiguration(state_root=str(root)),
            local,
            socket_directory=Path(feedback).parent / "sockets",
            conformance=(lifetime, registration),
        )
        try:
            yield HarnessCaseContext(
                WorkspaceTarget(root=str(checkout), host_path=str(checkout)),
                StagedDriver(runtime, local, slot, self.append),
            )
        finally:
            await runtime.close()


@pytest.fixture
def kora_conformance_adapter() -> SuiteFixture:
    return SuiteFixture()
