import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    DatabaseWriterFailure,
    DatabaseWriterRejected,
)
from kora.db.graph_value_json import GraphValueRejected, TextBudget
from kora.db.identifiers import Clock, IdentifierGenerator, is_identifier
from kora.db.run_revisions import pin_revision
from kora.engine.graph_execution_contract import check_detached_execution_contract
from kora.engine.graph_snapshot import GraphSnapshotLimits, acquire_graph_snapshot
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import ScopeDeadlineExpired, TransitionLocks
from kora.engine.run_materialization import (
    MaterializationRejected,
    prepare_run_materialization,
)
from kora.engine.run_promotion import (
    PromotionOutcome,
    promote_pending_run,
    promotion_scopes,
)
from kora.engine.run_promotion_read import (
    PromotionReadLimits,
    read_pending_promotion_scope,
)
from kora.ir.agent_secrets import UNENFORCED, execution_nodes
from kora.ir.agent_workspace import (
    PersonalHarness,
    RepositoryGrant,
    commit_id,
    pinned_workspace,
)
from kora.ir.checked_review import KINDS
from kora.ir.deployment_checks import DeploymentSelection, installation_findings
from kora.ir.document import GraphDocument
from kora.ir.personal_dag import MAX_EXPANDED_NODES
from kora.ir.topology import AgentNode, CommandNode

MAX_PROMOTION_NODES = 4


async def _resolve_ref(
    project: RepositoryGrant, ref: str, deadline: float
) -> str | None:
    if commit_id(ref):
        return ref
    if project.resolve is None or asyncio.get_running_loop().time() >= deadline:
        return None
    try:
        async with asyncio.timeout_at(deadline):
            return await project.resolve(ref)
    except TimeoutError:
        return None


def staging_node_limit(*, personal_codex: bool, checked_reviews: bool) -> int:
    if checked_reviews:
        return 0 if personal_codex else len(KINDS)
    return MAX_EXPANDED_NODES if personal_codex else MAX_PROMOTION_NODES


def recorded_inventory(nodes: dict[str, str]) -> bool:
    return nodes == KINDS or sorted(nodes.values()) in (
        ["agent"],
        ["agent", "human_input"],
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class StagingProfile:
    personal_codex: bool = False
    checked_reviews: bool = False
    team_agent: bool = False
    harness: str | None = None
    runtime_name: str | None = None
    repository_grants: tuple[RepositoryGrant, ...] = ()
    local_team: bool = False
    personal_harnesses: frozenset[PersonalHarness] = frozenset()

    @property
    def configured(self) -> bool:
        return (
            self.personal_codex
            or self.team_agent
            or self.checked_reviews
            or self.harness is not None
            or self.runtime_name is not None
        )

    def compatible(
        self, document: GraphDocument, *, recorded_routes: bool = False
    ) -> bool:
        harness = self.harness
        runtime = self.runtime_name
        if self.checked_reviews:
            if harness not in (None, "codex") or runtime not in (None, "local"):
                return False
            harness = "codex"
            runtime = "local"
        if harness is None:
            harness = next(
                (
                    node.config.harness
                    for _, node, _ in execution_nodes(document)
                    if isinstance(node, AgentNode)
                ),
                "codex",
            )
        selection = DeploymentSelection(
            harness,
            UNENFORCED,
            personal=self.personal_codex,
            team_agent=self.team_agent or self.checked_reviews,
            runtime_name=document.runtime.runtime if runtime is None else runtime,
            recorded_codex=self.checked_reviews,
            personal_harnesses=self.personal_harnesses,
            repository_grants=self.repository_grants,
            local_team=self.local_team,
        )
        return installation_findings(
            document, selection, recorded_routes=recorded_routes
        ).valid


@dataclass(frozen=True, slots=True)
class PendingPromotion:
    database: Database
    graph: GraphSnapshotLimits
    limits: PromotionReadLimits
    clock: Clock
    identifiers: IdentifierGenerator
    personal_codex: bool = False
    checked_reviews: bool = False
    team_agent: bool = False
    harness: str | None = None
    runtime_name: str | None = None
    repository_grants: tuple[RepositoryGrant, ...] = ()
    local_team: bool = False
    personal_harnesses: frozenset[PersonalHarness] = frozenset()

    def _compatible(self, canonical_ir: str) -> bool:
        profile = StagingProfile(
            personal_codex=self.personal_codex,
            checked_reviews=self.checked_reviews,
            team_agent=self.team_agent,
            harness=self.harness,
            runtime_name=self.runtime_name,
            personal_harnesses=self.personal_harnesses,
            repository_grants=self.repository_grants,
            local_team=self.local_team,
        )
        if not profile.configured:
            return True
        document = read_document(
            canonical_ir, TextBudget(self.graph.graph.resources.logical.ir_bytes)
        )
        return profile.compatible(document)

    async def process(
        self, run_id: str, *, deadline: float, stopped: Callable[[], bool]
    ) -> PromotionOutcome:
        limit = staging_node_limit(
            personal_codex=self.personal_codex or self.local_team,
            checked_reviews=self.checked_reviews,
        )
        if (
            not limit
            or (self.personal_codex and self.team_agent)
            or not is_identifier(run_id)
            or stopped()
        ):
            return PromotionOutcome.REFUSED
        timer = asyncio.timeout_at(deadline)
        try:
            async with self.database.read_snapshot(deadline=deadline) as reader:
                scope = await read_pending_promotion_scope(reader, run_id, self.limits)
                if scope is None or stopped():
                    return PromotionOutcome.REFUSED
                acquired = await acquire_graph_snapshot(reader, scope, self.graph)
            graph = acquired.graph
            pin = GraphVersionPin(
                scope.graph_id,
                scope.version_id,
                graph.digests[1].decode(graph.encoding),
            )
            checked = check_detached_execution_contract(
                graph,
                pin,
                scope,
                acquired.physical,
                acquired.owners,
                limits=self.graph.graph,
            )
            if not self._compatible(checked.canonical_ir):
                return PromotionOutcome.REFUSED
            materialization = prepare_run_materialization(
                checked,
                max_ir_bytes=self.graph.graph.resources.logical.ir_bytes,
                max_top_level_nodes=limit,
            )
            if self.checked_reviews and not recorded_inventory(
                {node.path: node.kind for node in materialization.nodes}
            ):
                return PromotionOutcome.REFUSED
            revisions: dict[str, tuple[str, str]] = {}
            if self.personal_codex and self.repository_grants:
                document = read_document(
                    checked.canonical_ir,
                    TextBudget(self.graph.graph.resources.logical.ir_bytes),
                )
                requested: set[str] = set()
                now = asyncio.get_running_loop().time()
                resolve_by = now + (deadline - now) * 0.75
                for _, node, _ in execution_nodes(document):
                    if not isinstance(node, (AgentNode, CommandNode)):
                        continue
                    request = pinned_workspace(
                        node.config.model_dump(mode="json", by_alias=True)
                    )
                    if request is None or request.repo in requested:
                        continue
                    requested.add(request.repo)
                    project = next(
                        (p for p in self.repository_grants if p.permits(request)), None
                    )
                    if project is None:
                        return PromotionOutcome.REFUSED
                    result = await _resolve_ref(project, request.rev, resolve_by)
                    if result is not None:
                        revisions[request.repo] = (request.rev, result)
            del acquired, graph, checked
            if stopped():
                return PromotionOutcome.REFUSED
            async with self.database.transaction(admission_deadline=deadline) as writer:
                async with timer:
                    locks = TransitionLocks(writer)
                    if stopped() or not await locks.acquire_run(run_id, wait=False):
                        return PromotionOutcome.REFUSED
                    await locks.acquire_scopes(
                        promotion_scopes(scope), deadline=deadline
                    )
                    if stopped():
                        return PromotionOutcome.REFUSED
                    outcome = await promote_pending_run(
                        writer,
                        locks,
                        scope,
                        pin,
                        materialization,
                        run_id,
                        self.clock,
                        self.identifiers,
                        self.limits,
                    )
                    if outcome == PromotionOutcome.APPLIED:
                        for repo, (ref, revision) in revisions.items():
                            await pin_revision(
                                writer, run_id, repo, ref, revision, self.clock()
                            )
                    return outcome
        except (
            GraphValueRejected,
            MaterializationRejected,
            UnicodeDecodeError,
            ScopeDeadlineExpired,
        ):
            return PromotionOutcome.REFUSED
        except (DatabaseSnapshotRejected, DatabaseWriterRejected) as error:
            if error.reason not in (
                DatabaseSnapshotFailure.DEADLINE,
                DatabaseWriterFailure.DEADLINE,
            ):
                raise
            return PromotionOutcome.REFUSED
        except TimeoutError:
            if not timer.expired():
                raise
            return PromotionOutcome.REFUSED
