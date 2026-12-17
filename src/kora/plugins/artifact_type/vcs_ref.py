from kora.ir import ContractViolation
from kora.ir.json import JsonValue
from kora.ir.vcs_ref import (
    VcsRef,
    VcsRefValidationError,
    parse_vcs_ref,
    summarize_vcs_ref,
    vcs_ref_revision_descriptor,
)
from kora.plugins.artifact_type.binding import (
    BuiltinArtifactType,
    configuration_schema,
    outcome_event,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.metadata import ProtocolName, ProviderMetadata


class VcsRefArtifactType(BuiltinArtifactType[VcsRef]):
    name: str = "VcsRef"
    _outcome = outcome_event("artifact_type.vcs_ref")
    _descriptor = staticmethod(vcs_ref_revision_descriptor)

    @staticmethod
    def _parse(payload: JsonValue) -> VcsRef | ContractViolation:
        try:
            return parse_vcs_ref(payload)
        except VcsRefValidationError as error:
            return error.violation

    def summary(self, payload: JsonValue, ctx: ProtocolContext) -> JsonValue:
        return summarize_vcs_ref(self._extract(payload, ctx, "summary"))


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.ARTIFACT_TYPE,
        "vcs_ref",
        VcsRefArtifactType,
        configuration_schema(),
        "1",
    )
