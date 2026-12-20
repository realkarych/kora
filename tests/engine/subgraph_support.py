import asyncio
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import cast

from sqlalchemy import select, update

from kora.db.connection import Database
from kora.db.dependency_reads import BodyIteration
from kora.db.tables import artifact_version, node_instance
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.agent_completion import record_attempt_completion
from kora.engine.claim_selection import ClaimDelivery
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.scheduler.subgraphs import SubgraphScheduler
from tests.engine.admission_processing_support import INTERVAL, LIMITS, SELECTION
from tests.engine.claim_support import ClaimCase
from tests.engine.graph_output_cases import child
from tests.engine.join_support import LOCAL, JoinCase, join_ir, prepared_graph_case
from tests.engine.test_agent_completion import REQUEST, SOURCE, closed_grant, publish


def loop_ir(maximum: int, timeout: str) -> JsonObject:
    raw = join_ir("all_success", optional=False, slots=2, routed=True)
    graph = child(raw, "graph")
    nodes = child(graph, "nodes")
    del nodes["join"]
    schema: JsonObject = {
        "type": "object",
        "properties": {"stop": {"type": "boolean"}, "left": {"type": "boolean"}},
        "required": ["stop", "left"],
    }
    child(nodes, "find", "config")["output_schema"] = schema
    child(nodes, "decide", "config")["cases"] = [
        {"when": "inputs.choice.left", "to": ["left"]}
    ]
    seed = child(
        join_ir("all_success", optional=False, slots=2, routed=False),
        "graph",
        "nodes",
        "left",
    )
    seed["attempt_invariant"] = True
    nodes["seed"] = seed
    child(nodes, "find")["inputs"] = {
        "prior": {"type": "StructuredOutput", "from": "seed", "output": "summary"}
    }
    nodes["exit"] = {
        "kind": "branch",
        "depends_on": ["left", "right"],
        "trigger_rule": "none_failed",
        "inputs": {
            "choice": {"type": "StructuredOutput", "from": "find", "output": "summary"}
        },
        "config": {
            "cases": [{"when": "inputs.choice.stop", "to": ["end"]}],
            "else": ["$fail_attempt"],
            "else_reason": "'retry'",
        },
    }
    end = child(
        join_ir("all_success", optional=False, slots=2, routed=True),
        "graph",
        "nodes",
        "left",
    )
    end["depends_on"] = ["exit"]
    del end["inputs"]
    nodes["end"] = end
    graph["subgraphs"] = {
        "trial": {
            "nodes": nodes,
            "limits": {"timeout": timeout},
            "retry": {"max_attempts": maximum, "retry_on": ["attempt_failed"]},
        }
    }
    after = child(
        join_ir("all_success", optional=False, slots=2, routed=False),
        "graph",
        "nodes",
        "right",
    )
    after["depends_on"] = ["loop"]
    graph["nodes"] = {
        "loop": {"kind": "subgraph", "config": {"body": "trial"}},
        "after": after,
    }
    return raw


@dataclass(frozen=True)
class Loop:
    graph: JoinCase
    database: Database
    outputs: dict[str, bytes]

    @property
    def scheduler(self) -> SubgraphScheduler:
        promotion = self.graph.promotion
        return SubgraphScheduler(
            AdmissionProcessor(
                self.database,
                LIMITS,
                SELECTION,
                LOCAL,
                promotion.clock.now,
                promotion.identifiers,
                2,
                2,
                INTERVAL,
            ),
            self.read,
        )

    async def read(self, identity: str) -> bytes:
        assert self.database.units_in_flight() == 0
        return self.outputs[identity]

    async def step(self, *, cancel: bool = False) -> bool:
        return await self.scheduler.process(
            self.graph.promotion.run_id,
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
            cancel=cancel,
        )

    async def queued(self, path: str) -> ClaimCase:
        async with self.database.read_transaction() as reader:
            fields = node_instance.c
            row = (
                await reader.execute(
                    select(
                        fields.id, fields.current_attempt_id, fields.subgraph_attempt
                    ).where(
                        fields.run_id == self.graph.promotion.run_id,
                        fields.node_path == path,
                        fields.status == "queued",
                    )
                )
            ).one_or_none()
        assert row is not None, path
        body = (
            BodyIteration(self.graph.ids["loop"], "loop", row[2])
            if path.startswith("loop@")
            else None
        )
        binding = replace(
            self.graph.source.binding,
            node_id=row[0],
            node_path=path,
            attempt_id=row[1],
            body=body,
        )
        worker = self.graph.worker
        return replace(
            worker,
            binding=binding,
            clock=self.graph.promotion.clock,
            query=worker.query.model_copy(update={"claim_id": binding.attempt_id}),
        )

    async def start(self, path: str) -> tuple[ClaimCase, ClaimDelivery]:
        case = await self.queued(path)
        decision = await case.claim(self.database)
        assert decision.delivery is not None
        return case, decision.delivery

    async def finish(self, path: str, data: bytes = b"{}") -> None:
        case, delivery = await self.start(path)
        claim = child(ObjectReader(delivery.encode().decode()).object(), "claim")
        digests = {
            cast(list[str], item["path"])[-1]: cast(str, item["contract_digest"])
            for item in cast(list[JsonObject], claim["output_contract"])
        }
        subgraph_claim = (
            (await case.prepare(self.database)).snapshot if case.binding.body else None
        )
        async with closed_grant(
            self.database, case, delivery.system, ordinary=True
        ) as (
            context,
            current,
        ):
            await publish(context, current, digests=digests)
            artifact = artifact_version.c
            version = await context.connection.scalar(
                update(artifact_version)
                .where(
                    artifact.attempt_id == case.binding.attempt_id,
                    artifact.output_name == "summary",
                )
                .values(payload_digest=sha256(data).hexdigest(), size=len(data))
                .returning(artifact.id)
            )
            assert isinstance(version, str)
            self.outputs[version] = data
            await record_attempt_completion(
                context,
                current,
                REQUEST,
                SOURCE,
                None,
                "agent",
                False,
                subgraph_claim=subgraph_claim,
            )


async def loop_case(database: Database, timeout: str = "10m") -> Loop:
    graph = await prepared_graph_case(
        database, loop_ir(2, timeout), "loop", 2, subgraph_retries=True
    )
    return Loop(graph, database, {})


async def first_iteration(loop: Loop) -> None:
    assert await loop.step()
    assert await loop.step()
    await loop.finish("loop@1.seed")
    assert await loop.step()
    await loop.finish("loop@1.find", b'{"left":true,"stop":false}')
    assert await loop.step()
    assert await loop.step()
    assert await loop.step()
    await loop.finish("loop@1.left")
