import asyncio
from dataclasses import dataclass, replace
from typing import cast

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_limits import READ
from kora.db.attempt_capacity import AttemptCapacity, read_attempt_capacity
from kora.db.connection import Database
from kora.db.graph_resource_transport import graph_resource_binary_projection
from kora.db.tables import graph_version, graph_version_read_admission, node_instance
from kora.engine.admission_snapshot import acquire_admission_snapshot
from kora.engine.agent_completion import finish_agent, record_attempt_completion
from kora.engine.attempt_admission import (
    AttemptAdmissionState,
    PreparedAttemptAdmission,
    admit_attempt,
)
from kora.engine.attempt_capacity import prepare_graph_caps
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.attempt_preparation import prepare_attempt_admission
from kora.engine.attempt_publication import read_published_inputs
from kora.engine.claim_selection import ClaimDelivery
from kora.engine.dependency_rules import DependencyOutcome
from kora.engine.dependency_settlement import (
    DependencySettlementState,
    read_dependencies,
    settle_dependencies,
)
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_types import read_document
from kora.engine.readiness import ReadinessNode, graph_readiness
from kora.engine.run_materialization import prepare_run_materialization
from kora.ir import ErrorClass
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.graph_json import ObjectReader, TextBudget
from kora.ir.json import JsonObject
from tests.db.seed import FakeClock, Seeder
from tests.engine.admission_snapshot_support import LIMITS as SNAPSHOT_LIMITS
from tests.engine.admission_snapshot_support import checked as check_snapshot
from tests.engine.admission_wait_support import INTERVAL, LIMITS
from tests.engine.attempt_admission_support import (
    INSTALLATION,
    PREPARATION_LIMITS,
    SELECTION,
    AttemptAdmissionCase,
    attempt_admission_case,
)
from tests.engine.claim_support import ClaimCase, register_claim_worker
from tests.engine.dependency_settlement_support import DependencyCase
from tests.engine.expiry_support import expiry_context
from tests.engine.graph_output_cases import child, output_document
from tests.engine.promotion_support import PromotionCase, insert_pending
from tests.engine.test_agent_completion import REQUEST, SOURCE, closed_grant, publish
from tests.engine.test_graph_execution_contract import LIMITS as GRAPH_LIMITS
from tests.engine.test_readiness import save_readiness_source

MAX_IR = GRAPH_LIMITS.resources.logical.ir_bytes
LOCAL = replace(INSTALLATION, harness="codex")


def join_ir(
    rule: str, *, optional: bool, slots: int | None, routed: bool
) -> JsonObject:
    raw = output_document()
    if slots is not None:
        child(raw, "runtime")["concurrency"] = {
            "max_running_nodes": slots,
            "max_running_runs": 1,
        }
    nodes = child(raw, "graph", "nodes")
    nodes.clear()
    names = ("join", "right", "left")
    for name in (*names, "find") if routed else names:
        node = child(output_document(), "graph", "nodes", "producer")
        node["outputs"] = {
            "summary": {"type": "StructuredOutput"},
            "session": {"type": "AgentSession"},
        }
        node["config"] = {
            "harness": "codex",
            "workspace": {"repo": "local"},
            "prompt": name,
            "output_schema": {"type": "object"},
        }
        node["inputs"] = {"data": {"from": "$params", "type": "StructuredOutput"}}
        nodes[name] = node
    child(nodes, "join").update(
        {
            "depends_on": ["left"],
            "trigger_rule": rule,
            "inputs": {
                "second": {
                    "from": "right",
                    "output": "summary",
                    "type": "StructuredOutput",
                    "optional": optional,
                },
                "first": {
                    "from": "left",
                    "output": "summary",
                    "type": "StructuredOutput",
                },
            },
        }
    )
    if routed:
        summary: JsonObject = {
            "from": "find",
            "output": "summary",
            "type": "StructuredOutput",
        }
        nodes["decide"] = {
            "kind": "branch",
            "inputs": {"choice": summary},
            "config": {"cases": [{"when": "true", "to": ["left"]}], "else": ["right"]},
        }
        for target in ("left", "right"):
            child(nodes, target).update(
                {
                    "inputs": {"source": summary},
                    "depends_on": ["decide"],
                    "trigger_rule": "all_done",
                }
            )
        child(nodes, "join")["depends_on"] = ["left", "decide"]
    return raw


@dataclass(frozen=True)
class JoinCase:
    source: AttemptAdmissionCase
    ids: dict[str, str]
    worker: ClaimCase

    @property
    def promotion(self) -> PromotionCase:
        return self.source.promotion

    def node(self, path: str) -> ReadinessNode:
        return next(node for node in self.source.readiness.nodes if node.path == path)

    async def outcome(
        self, database: Database, path: str = "join"
    ) -> DependencyOutcome:
        node = self.node(path)
        async with database.read_snapshot() as reader:
            decision = await read_dependencies(
                reader,
                self.promotion.run_id,
                node,
                tuple(self.node(name) for name in node.predecessors),
            )
        return decision.outcome

    async def reload(self, database: Database) -> "JoinCase":
        snapshot = await acquire_admission_snapshot(
            database,
            self.ids["join"],
            SNAPSHOT_LIMITS,
            observed_at=self.promotion.clock.now(),
            periodic_recheck=False,
            deadline=asyncio.get_running_loop().time() + 10,
        )
        checked = check_snapshot(
            snapshot.graph, self.promotion.pin, self.promotion.scope
        )
        document = read_document(checked.canonical_ir, TextBudget(MAX_IR))
        readiness = graph_readiness(checked.scope, checked.pin, document.graph)
        return replace(
            self, source=replace(self.source, checked=checked, readiness=readiness)
        )

    async def prepare(
        self,
        database: Database,
        path: str,
        *,
        installation: DeploymentSelection = LOCAL,
    ) -> PreparedAttemptAdmission:
        source = self.source
        binding = replace(
            source.binding,
            node_id=self.ids[path],
            node_path=path,
            attempt_id=self.promotion.identifiers.new(),
        )
        async with database.read_snapshot() as reader:
            published = await read_published_inputs(
                reader, self.promotion.run_id, source.readiness, self.node(path)
            )
        return prepare_attempt_admission(
            source.checked,
            source.readiness,
            source.params,
            binding,
            source.price,
            source.policy,
            SELECTION,
            installation,
            published=published,
            sources=LIMITS,
            limits=PREPARATION_LIMITS,
        )

    async def apply(
        self,
        writer: AsyncConnection,
        prepared: PreparedAttemptAdmission,
        wait_id: str | None = None,
    ) -> AttemptAdmissionState:
        return await admit_attempt(
            await expiry_context(writer, self.promotion),
            prepared,
            LIMITS,
            prepare_graph_caps(self.source.checked, max_ir_bytes=MAX_IR),
            global_limit=2,
            runtime_limit=2,
            interval=INTERVAL,
            expected_wait_id=wait_id,
            periodic_recheck=wait_id is not None,
        )

    async def admit(
        self,
        database: Database,
        prepared: PreparedAttemptAdmission,
        wait_id: str | None = None,
    ) -> AttemptAdmissionState:
        async with database.transaction() as writer:
            return await self.apply(writer, prepared, wait_id)

    async def capacity(self, database: Database) -> AttemptCapacity:
        scope = self.promotion.scope
        async with database.read_transaction() as reader:
            return await read_attempt_capacity(
                reader,
                namespace_id=scope.namespace_id,
                graph_id=scope.graph_id,
                run_id=self.promotion.run_id,
                runtime="local",
            )

    def claim(self, prepared: PreparedAttemptAdmission) -> ClaimCase:
        return replace(
            self.worker,
            binding=prepared.binding,
            query=self.worker.query.model_copy(
                update={"claim_id": prepared.binding.attempt_id}
            ),
        )

    async def start(
        self, database: Database, path: str
    ) -> tuple[ClaimCase, ClaimDelivery]:
        prepared = await self.prepare(database, path)
        assert await self.admit(database, prepared) is AttemptAdmissionState.QUEUED
        claim = self.claim(prepared)
        decision = await claim.claim(database)
        assert decision.outcome is ClaimOutcome.GRANTED
        assert decision.delivery is not None
        return claim, decision.delivery

    async def settle(
        self, database: Database, path: str = "join"
    ) -> DependencySettlementState:
        return await DependencyCase(
            self.promotion, self.source.readiness, self.ids
        ).settle(database, path)

    async def finish(
        self,
        database: Database,
        claim: ClaimCase,
        delivery: ClaimDelivery,
        *,
        failed: bool = False,
    ) -> DependencySettlementState:
        outputs = cast(
            list[JsonObject],
            child(ObjectReader(delivery.encode().decode()).object(), "claim")[
                "output_contract"
            ],
        )
        digests = {
            cast(list[str], entry["path"])[-1]: cast(str, entry["contract_digest"])
            for entry in outputs
        }
        async with closed_grant(database, claim, delivery.system) as (
            authority,
            current,
        ):
            if not failed:
                await publish(authority, current, digests=digests)
            if claim.binding.node_path == "join":
                await finish_agent(
                    authority,
                    current,
                    request_digest=REQUEST,
                    source_binding_digest=SOURCE,
                    error=None,
                )
                return DependencySettlementState.UNCHANGED
            await record_attempt_completion(
                authority,
                current,
                REQUEST,
                None if failed else SOURCE,
                ErrorClass.HARNESS_ERROR if failed else None,
                "agent",
                True,
            )
            return await settle_dependencies(
                authority,
                self.promotion.pin,
                self.source.readiness,
                self.ids["join"],
                "join",
            )


async def join_case(
    database: Database,
    rule: str = "all_success",
    *,
    optional: bool = False,
    slots: int | None = 2,
    worker_slots: int = 2,
    routed: bool = False,
) -> JoinCase:
    raw = join_ir(rule, optional=optional, slots=slots, routed=routed)
    return await prepared_graph_case(database, raw, "left", worker_slots)


async def prepared_graph_case(
    database: Database,
    raw: JsonObject,
    root: str,
    worker_slots: int,
    *,
    subgraph_retries: bool = False,
) -> JoinCase:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        scope = GraphResourceScope(
            namespace, await seed.graph(namespace), seed.new_id()
        )
    checked = await save_readiness_source(
        database, scope, raw, subgraph_retries=subgraph_retries
    )
    document = read_document(checked.canonical_ir, TextBudget(MAX_IR))
    readiness = graph_readiness(scope, checked.pin, document.graph)
    materialization = prepare_run_materialization(
        checked, max_ir_bytes=MAX_IR, max_top_level_nodes=5
    )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        size = await writer.scalar(
            select(
                func.length(
                    graph_resource_binary_projection(
                        database.dialect, graph_version.c.resources
                    )
                )
            ).where(graph_version.c.id == scope.version_id)
        )
        await writer.execute(
            insert(graph_version_read_admission).values(
                graph_version_id=scope.version_id,
                format_version=1,
                db_input_bytes=1_000_000,
                resource_transport_bytes=size,
            )
        )
        promotion = await insert_pending(
            writer,
            PromotionCase(
                scope,
                checked.pin,
                materialization,
                seed.new_id(),
                seed.new_id(),
                FakeClock(),
                seed.generator,
            ),
        )
    source = await attempt_admission_case(
        database,
        promotion=promotion,
        node_path=root,
        readiness=readiness,
        graph_limits=READ if subgraph_retries else GRAPH_LIMITS,
    )
    async with database.read_transaction() as reader:
        ids = {
            str(row[0]): str(row[1])
            for row in await reader.execute(
                select(node_instance.c.node_path, node_instance.c.id).where(
                    node_instance.c.run_id == promotion.run_id
                )
            )
        }
    worker = await register_claim_worker(
        database, source.binding, checked.pin, capacity=worker_slots
    )
    return JoinCase(source, ids, worker)
