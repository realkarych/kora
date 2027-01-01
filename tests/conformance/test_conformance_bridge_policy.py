from dataclasses import dataclass
from pathlib import Path

import pytest

from kora.conformance.bridge import (
    ConformanceSelection,
    ConstructorArguments,
    PreparedConformance,
)
from kora.conformance.inputs import ConformanceInputError, InputReason
from kora.conformance.policy import PolicyConformanceInputs
from kora.ir.json import JsonObject
from kora.protocols._policy_factory import PolicyFactory
from kora.protocols.lifetime import ConformanceLifetime
from kora.protocols.metadata import ProtocolName, ProviderMetadata
from tests.conformance.lifetime_support import owned_lifetime
from tests.conformance.policies import ReferencePolicy, reference_calls
from tests.conformance.test_shared_policy_checks import (
    configuration_effect,
    failing_input,
)


class ConfiguredPolicy(ReferencePolicy):
    def __init__(self) -> None:
        self.deployment_schema: JsonObject = {"type": "object", "required": ["mode"]}
        self.config_schema: JsonObject = {"type": "object", "required": ["deny"]}


@dataclass(frozen=True)
class ConfiguredFactory(PolicyFactory):
    receiver: ConfiguredPolicy

    def __call__(self, configuration: JsonObject) -> ConfiguredPolicy:
        assert configuration == {"mode": "test"}
        return self.receiver


class PolicyAdapter:
    def __init__(self) -> None:
        self.cleaned: list[object | None] = []
        self.exercises = PolicyConformanceInputs(
            failing_input, reference_calls(), configuration_effect
        )

    async def prepare(
        self,
        config: JsonObject,
        fixture_data: JsonObject,
        lifetime: ConformanceLifetime,
    ) -> PreparedConformance:
        return self

    def bind_configuration(self, config: JsonObject) -> ConstructorArguments:
        return ConstructorArguments((config,))

    async def cleanup(self, instance: object | None) -> None:
        self.cleaned.append(instance)


@pytest.mark.asyncio
async def test_policy_selection_retains_both_schemas_before_preparation(
    tmp_path: Path,
) -> None:
    receiver = ConfiguredPolicy()
    factory = ConfiguredFactory(receiver.config_schema, receiver)
    metadata = ProviderMetadata(
        ProtocolName.POLICY, "custom", factory, receiver.deployment_schema, "1"
    )
    selection = ConformanceSelection(metadata, b'{"mode":"test"}')
    adapter = PolicyAdapter()
    metadata.config_schema.clear()
    factory.rule_schema.clear()

    async with owned_lifetime(tmp_path) as lifetime:
        async with selection.prepare(adapter, lifetime) as invocation:
            instance = invocation.instance
            configuration = invocation.configuration

    assert instance is receiver
    assert configuration == {"mode": "test"}
    assert adapter.cleaned == [receiver]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("deployment", InputReason.INSTANCE_SCHEMA_MISMATCH),
        ("rules", InputReason.INSTANCE_SCHEMA_MISMATCH),
        ("invalid_rules", InputReason.INSTANCE_SCHEMA_INVALID),
        ("legacy", InputReason.INSTANCE_SCHEMA_MISMATCH),
    ],
)
async def test_policy_schema_refusal_cleans_the_exact_instance_before_exercises(
    tmp_path: Path, change: str, reason: InputReason
) -> None:
    receiver = ConfiguredPolicy()
    factory = ConfiguredFactory(receiver.config_schema, receiver)
    metadata = ProviderMetadata(
        ProtocolName.POLICY,
        "allow_deny",
        factory.__call__ if change == "legacy" else factory,
        receiver.deployment_schema,
        "1",
    )
    selection = ConformanceSelection(metadata, b'{"mode":"test"}')
    adapter = PolicyAdapter()
    if change == "deployment":
        receiver.deployment_schema["additionalProperties"] = False
    elif change == "rules":
        receiver.config_schema["additionalProperties"] = False
    elif change == "invalid_rules":
        receiver.config_schema["type"] = "array"

    async with owned_lifetime(tmp_path) as lifetime:
        with pytest.raises(ConformanceInputError) as caught:
            async with selection.prepare(adapter, lifetime):
                pytest.fail("mismatched policy reached exercises")

    assert caught.value.reason is reason
    assert adapter.cleaned == [receiver]


def test_policy_selection_validates_the_rule_schema_independently() -> None:
    receiver = ConfiguredPolicy()
    factory = ConfiguredFactory({"type": "object", "required": 1}, receiver)
    metadata = ProviderMetadata(
        ProtocolName.POLICY, "custom", factory, receiver.deployment_schema, "1"
    )

    with pytest.raises(ConformanceInputError) as caught:
        ConformanceSelection(metadata, b'{"mode":"test"}')

    assert caught.value.reason is InputReason.SCHEMA_INVALID
