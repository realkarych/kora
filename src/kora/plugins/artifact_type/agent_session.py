from kora.ir import ContractViolation
from kora.ir.agent_session import (
    AgentSession,
    AgentSessionValidationError,
    agent_session_revision_descriptor,
    parse_agent_session,
    summarize_agent_session,
)
from kora.ir.json import JsonValue
from kora.plugins.artifact_type.binding import (
    BuiltinArtifactType,
    configuration_schema,
    outcome_event,
)
from kora.protocols.common import ProtocolContext
from kora.protocols.metadata import ProtocolName, ProviderMetadata


class AgentSessionArtifactType(BuiltinArtifactType[AgentSession]):
    name: str = "AgentSession"
    _outcome = outcome_event("artifact_type.agent_session")
    _descriptor = staticmethod(agent_session_revision_descriptor)

    @staticmethod
    def _parse(payload: JsonValue) -> AgentSession | ContractViolation:
        try:
            return parse_agent_session(payload)
        except AgentSessionValidationError as error:
            return error.violation

    def summary(self, payload: JsonValue, ctx: ProtocolContext) -> JsonValue:
        return summarize_agent_session(self._extract(payload, ctx, "summary"))


def provider_metadata() -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.ARTIFACT_TYPE,
        "agent_session",
        AgentSessionArtifactType,
        configuration_schema(),
        "1",
    )
