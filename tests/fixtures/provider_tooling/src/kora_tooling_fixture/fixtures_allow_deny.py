import pytest

from kora.conformance.bridge import ConstructorArguments
from kora.conformance.policy import PolicyConformanceInputs
from kora.ir import ToolPolicy
from kora.ir.json import JsonObject
from kora.protocols.common import ProtocolContext
from kora.protocols.policy import Policy, PolicyLayers
from kora_tooling_fixture.configured_policy import Adapter, calls, failure


async def default_policy(
    provider: Policy, config: JsonObject, context: ProtocolContext
) -> None:
    layers = PolicyLayers(ToolPolicy(), ToolPolicy())

    result = await provider.decide(calls().shell, layers, (), context)

    assert config == {}
    assert result.allow


class AllowDenyAdapter(Adapter):
    exercises = PolicyConformanceInputs(failure, calls(), default_policy)

    def bind_configuration(self, config: JsonObject) -> ConstructorArguments:
        return ConstructorArguments((config,))


@pytest.fixture
def kora_conformance_adapter() -> AllowDenyAdapter:
    return AllowDenyAdapter()
