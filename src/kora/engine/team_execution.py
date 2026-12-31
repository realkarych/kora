from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.engine.claim_context import ClaimAccessRejected, ClaimQuery
from kora.engine.repair_plan import RepairPlan
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.agent_workspace import RepositoryGrant
from kora.ir.checked_review import checked_review
from kora.ir.deployment_checks import DeploymentSelection, installation_findings
from kora.ir.document import GraphDocument
from kora.ir.inbox import inbox_graph
from kora.ir.json import JsonObject
from kora.ir.node import ToolPolicy
from kora.ir.topology import AgentNode
from kora.protocols.worker_claim_policy import EXECUTION_REQUIREMENTS

if TYPE_CHECKING:
    from kora.engine.custom_publishers import PublicationPlan

AGENT_FIELDS = frozenset(
    {"harness", "prompt", "workspace", "tool_policy", "output_schema"}
)


def supported_tools(policy: ToolPolicy | MISSING) -> bool:
    return policy is MISSING or (not policy.allow and not policy.deny)


def supported_attempt_policy(
    policy: JsonObject, *, installed_team: bool = False
) -> bool:
    if installed_team and any(
        field in policy for field in (*EXECUTION_REQUIREMENTS, "tool_policy")
    ):
        return False
    rules = ToolPolicy.model_validate(policy.get("tool_policy", {}))
    return (
        "daily_budget_usd" not in policy
        and policy.get("require_protected_execution") is not True
        and policy.get("require_protected_resources") is not True
        and supported_tools(rules)
    )


@dataclass(frozen=True, slots=True)
class TeamExecution:
    harness: str
    runtime: str
    worker_id: str
    incarnation_id: str
    execution_domain_id: str
    confirmed: Callable[[], bool]
    namespace_id: str | None = None
    current_registration: Callable[[AsyncConnection, bool], Awaitable[bool]] | None = (
        None
    )

    recorded_supervisor: Callable[[object], bool] | None = None
    recorded_profile: str | None = None
    recorded_prompts: frozenset[str] = frozenset()
    recorded_topic: Callable[[str, tuple[str, ...]], bool] | None = None
    recorded_claim: Callable[[AsyncConnection, str], Awaitable[bool]] | None = None
    docker_image_digest: str | None = None
    local_team: bool = False
    repository_grants: tuple[RepositoryGrant, ...] = ()
    repair: RepairPlan | None = None
    publication: "PublicationPlan | None" = None
    store_patches: bool = False

    async def available_for(
        self, connection: AsyncConnection, namespace_id: str, *, lock: bool
    ) -> bool:
        if self.namespace_id is None:
            return self.current_registration is None
        return (
            namespace_id == self.namespace_id
            and self.current_registration is not None
            and await self.current_registration(connection, lock)
        )

    def matches(self, query: ClaimQuery) -> bool:
        return (
            self.runtime == query.runtime
            and self.worker_id == query.worker_id
            and self.incarnation_id == query.incarnation_id
            and self.execution_domain_id == query.execution_domain_id
            and self.confirmed() is True
        )

    def require_match(self, query: ClaimQuery) -> None:
        if not self.matches(query):
            raise ClaimAccessRejected("stale")

    @property
    def checked_reviews(self) -> bool:
        return (
            self.harness == "codex"
            and self.runtime == "local"
            and self.namespace_id is not None
            and self.recorded_supervisor is not None
            and self.recorded_claim is not None
            and self.recorded_profile is not None
        )

    def supports(self, document: GraphDocument) -> bool:
        graph = document.graph
        if checked_review(document) is not None:
            return self.checked_reviews and self.confirmed() is True
        if self.local_team:
            selection = DeploymentSelection(
                self.harness,
                UNENFORCED,
                team_agent=True,
                local_team=True,
                repository_grants=self.repository_grants,
            )
            return (
                self.runtime == "local"
                and self.namespace_id is not None
                and self.confirmed() is True
                and installation_findings(document, selection).valid
            )
        review = self.namespace_id is not None and inbox_graph(graph.nodes)
        return (
            self.confirmed() is True
            and document.runtime.runtime == self.runtime
            and document.runtime.protected_paths in (MISSING, ())
            and document.secrets is MISSING
            and graph.subgraphs is MISSING
            and bool(graph.nodes)
            and all(
                (review and node.kind == "human_input")
                or isinstance(node, AgentNode)
                and node.config.harness == self.harness
                and node.protected_paths in (MISSING, ())
                and supported_tools(node.config.tool_policy)
                and not node.config.extensions
                and node.config.model_fields_set - {"extensions"} <= AGENT_FIELDS
                for node in graph.nodes.values()
            )
        )
