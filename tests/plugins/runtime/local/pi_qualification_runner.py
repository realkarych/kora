import sys
from dataclasses import replace

from kora.observability import ProcessDiagnostics
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.plugins.runtime.local.agent import AgentSources
from kora.plugins.runtime.local.installation import InstallationConfiguration
from kora.plugins.runtime.local.pi_qualification import QualificationOwner
from kora.plugins.runtime.local.production import production_sources
from kora.plugins.runtime.local.supervisor import run
from kora.protocols.common import ProtocolContext
from kora.protocols.harness import AgentExecution
from kora.protocols.identity import ProcessIdentity
from kora.protocols.policy import PolicyDecision, PolicyLayers, ToolCallRequest
from kora.runner.calls import PolicyCallFailed


class RefusingPolicy(AllowDenyPolicy):
    def policy(self, execution: AgentExecution) -> "RefusingPolicy":
        return self

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
        ctx: ProtocolContext,
    ) -> PolicyDecision:
        assert ctx.secret_admission is None
        assert ctx.request_digest is None
        if sys.argv[3] == "invalid":
            return PolicyDecision(False, "request_invalid")
        raise PolicyCallFailed("timeout" if sys.argv[3] == "timeout" else "error")


def qualified(
    diagnostics: ProcessDiagnostics, installation: InstallationConfiguration
) -> AgentSources:
    owner = QualificationOwner(
        sys.argv[1], ProcessIdentity.model_validate_json(sys.argv[2])
    )
    sources = production_sources(diagnostics, installation)
    if sys.argv[3] in ("timeout", "error", "invalid"):
        sources = replace(sources, policies=RefusingPolicy())
    return replace(sources, qualification_owner=owner)


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[4:], qualified))
