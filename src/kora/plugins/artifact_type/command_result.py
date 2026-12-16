from kora.ir import ContractViolation
from kora.ir.command_result import (
    CommandResult,
    CommandResultValidationError,
    command_result_revision_descriptor,
    parse_command_result,
    summarize_command_result,
)
from kora.ir.json import JsonValue
from kora.plugins.artifact_type.binding import (
    BuiltinArtifactType,
    configuration_schema,
    outcome_event,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.metadata import ProtocolName, ProviderMetadata


class CommandResultArtifactType(BuiltinArtifactType[CommandResult]):
    name: str = "CommandResult"
    _outcome = outcome_event("artifact_type.command_result")
    _descriptor = staticmethod(command_result_revision_descriptor)

    @staticmethod
    def _parse(payload: JsonValue) -> CommandResult | ContractViolation:
        try:
            return parse_command_result(payload)
        except CommandResultValidationError as error:
            return error.violation

    def summary(self, payload: JsonValue, ctx: ProtocolContext) -> JsonValue:
        return summarize_command_result(self._extract(payload, ctx, "summary"))


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.ARTIFACT_TYPE,
        "command_result",
        CommandResultArtifactType,
        configuration_schema(),
        "1",
    )
