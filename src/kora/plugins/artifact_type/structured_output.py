from kora.ir import ContractViolation
from kora.ir.json import JsonValue
from kora.ir.structured_output import (
    StructuredOutput,
    StructuredOutputValidationError,
    parse_structured_output,
    structured_output_revision_descriptor,
    summarize_structured_output,
)
from kora.plugins.artifact_type.binding import (
    BuiltinArtifactType,
    configuration_schema,
    outcome_event,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.metadata import ProtocolName, ProviderMetadata


class StructuredOutputArtifactType(BuiltinArtifactType[StructuredOutput]):
    name: str = "StructuredOutput"
    _outcome = outcome_event("artifact_type.structured_output")
    _descriptor = staticmethod(structured_output_revision_descriptor)

    @staticmethod
    def _parse(payload: JsonValue) -> StructuredOutput | ContractViolation:
        try:
            return parse_structured_output(payload)
        except StructuredOutputValidationError as error:
            return error.violation

    def summary(self, payload: JsonValue, ctx: ProtocolContext) -> JsonValue:
        return summarize_structured_output(self._extract(payload, ctx, "summary"))


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.ARTIFACT_TYPE,
        "structured_output",
        StructuredOutputArtifactType,
        configuration_schema(),
        "1",
    )
