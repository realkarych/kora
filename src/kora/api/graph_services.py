from collections.abc import Callable
from dataclasses import dataclass, field

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.engine.start_acceptance import ManualStartSelection, StartReads
from kora.engine.team_execution import TeamExecution
from kora.ir.agent_secrets import RuntimeEnforcement
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.diagnostic_collection import DiagnosticCollection
from kora.ir.document import GraphDocument
from kora.protocols.runtime import RuntimeCapabilities
from kora.protocols.time import Clock


@dataclass(frozen=True, slots=True)
class GraphServices:
    database: Database
    preparer: DeploymentPreparer
    selection: DeploymentSelection
    identifiers: IdentifierGenerator
    team_execution: TeamExecution | None = None
    reads: StartReads = field(default_factory=StartReads, compare=False)

    capability_check: Callable[[GraphDocument], DiagnosticCollection] | None = None

    def start_selection(self, clock: Clock) -> ManualStartSelection:
        return ManualStartSelection(
            self.database, self.team_execution, clock.now, reads=self.reads
        )


def deployment_selection(
    harness: str,
    capabilities: RuntimeCapabilities,
    *,
    reads_heads: bool = False,
) -> DeploymentSelection:
    return DeploymentSelection(
        harness,
        RuntimeEnforcement(
            enforces_network_policy=capabilities.enforces_network_policy,
            isolates_tool_secrets=capabilities.isolates_tool_secrets,
        ),
        reads_heads=reads_heads,
    )
