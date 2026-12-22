from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.transactions import (
    writer_transaction,
)
from kora.engine.agent_records import AgentArtifact
from kora.ir.json import JsonObject
from kora.models.worker_claims import WorkerClaim
from kora.protocols.common import ProtocolContext
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from kora.standalone.report_result import ReportRequest
from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    running_scenario,
    scenario,
    storage_dir,
)

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]


@pytest.mark.asyncio
async def test_group_targets_and_transitive_skip_preserve_completed_sinks(
    scenario: Scenario,
) -> None:
    body = """
    find = node.transform(
        "find", op="project", inputs={"p":"$params"},
        spec={"ids":"p.ids"}, output_schema=Ids,
    )
    branch(
        "choose", inputs={"m":find.output}, when="size(inputs.m.ids) == 1",
        then=(link, witness), otherwise=review,
    )
    link = node.transform(
        "link", op="project", inputs={"m":find.output},
        spec={"text":{"literal":"linked"}}, output_schema=Note,
    )
    witness = node.transform(
        "witness", op="project", inputs={"m":find.output},
        spec={"text":{"literal":"observed"}}, output_schema=Note,
    )
    review = node.transform(
        "review", op="project", inputs={"m":find.output},
        spec={"text":{"literal":"reviewed"}}, output_schema=Note,
    )
    confirm = node.transform(
        "confirm", op="project", inputs={"r":review.output},
        spec={"text":"r.text"}, output_schema=Note,
    )
    audit = node.transform(
        "audit", op="project", trigger_rule="one_success",
        inputs={"a":optional(select(link.output,"text")), "b":optional(confirm.output)},
        spec={"text":{"coalesce":["a","b.text"]}}, output_schema=Note,
    )
    """

    output = await scenario.execute(body, {"ids": ["A"]}, {})

    assert output == {"text": "linked"}
    assert scenario.states["audit"] == scenario.states["witness"] == "succeeded"
    assert scenario.states["review"] == scenario.states["confirm"] == "skipped"


@pytest.mark.asyncio
async def test_nested_optional_join_skips_only_the_inactive_subtree(
    scenario: Scenario,
) -> None:
    body = """
    seed = node.transform(
        "seed", op="project", inputs={"p":"$params"},
        spec={"ids":"p.ids"}, output_schema=Ids,
    )
    branch(
        "outer", inputs={"s":seed.output}, when="size(inputs.s.ids) == 0",
        then=x, otherwise=inner,
    )
    inner = branch(
        "inner", inputs={"s":seed.output}, when="size(inputs.s.ids) == 1",
        then=y, otherwise=z,
    )
    x = node.transform(
        "x", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"x"}}, output_schema=Note,
    )
    y = node.transform(
        "y", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"y"}}, output_schema=Note,
    )
    z = node.transform(
        "z", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"z"}}, output_schema=Note,
    )
    yz = node.transform(
        "yz", op="project", inputs={"y":optional(y.output),"z":optional(z.output)},
        spec={"text":{"coalesce":["y.text","z.text"]}},
        trigger_rule="one_success", output_schema=Note,
    )
    final = node.transform(
        "final", op="project", inputs={"x":optional(x.output),"yz":optional(yz.output)},
        spec={"text":{"coalesce":["x.text","yz.text"]}},
        trigger_rule="one_success", output_schema=Note,
    )
    """

    first = await scenario.execute(body, {"ids": []}, {})
    skipped = scenario.states
    second = await scenario.execute(body, {"ids": ["a"]}, {})
    third = await scenario.execute(body, {"ids": ["a", "b"]}, {})

    assert [first, second, third] == [{"text": name} for name in "xyz"]
    assert all(skipped[name] == "skipped" for name in ("inner", "y", "z", "yz"))
    assert scenario.states["yz"] == scenario.states["final"] == "succeeded"


@pytest.mark.asyncio
async def test_branch_aliases_share_one_verified_read_before_writer(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    aliases = ", ".join(
        f'"{port}{index}": {port}.output'
        for port in ("first", "second")
        for index in range(16)
    )
    body = """
    first = node.transform(
        "first", op="project", inputs={"p":"$params"},
        spec={"text":"p.text"}, output_schema=Note,
    )
    second = node.transform(
        "second", op="project", inputs={"f":first.output},
        spec={"text":"f.text"}, output_schema=Note,
    )
    branch(
        "test", inputs={ALIASES}, when="inputs.first0.text == inputs.second15.text",
        then=link, otherwise=review,
    )
    link = node.transform(
        "link", op="project", inputs={"s":second.output},
        spec={"text":{"literal":"ok"}}, output_schema=Note,
    )
    review = node.transform(
        "review", op="project", inputs={"s":second.output},
        spec={"text":{"literal":"review"}}, output_schema=Note,
    )
    """.replace("ALIASES", aliases)
    reads: list[str] = []
    observed: list[tuple[int, int]] = []

    class MeasuredStorage(AgentArtifacts):
        async def read(
            self,
            ctx: ProtocolContext,
            *,
            storage_ref: str,
            size: int,
            payload_digest: str,
            type_name: str,
        ) -> JsonObject:
            if type_name == "StructuredOutput":
                reads.append(storage_ref)
            return await super().read(
                ctx,
                storage_ref=storage_ref,
                size=size,
                payload_digest=payload_digest,
                type_name=type_name,
            )

    class MeasuredRecords(AgentRecords):
        async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
            reads.clear()
            return await super().prepare_report(claim)

        async def publish(
            self,
            connection: AsyncConnection,
            claim: WorkerClaim,
            artifacts: tuple[AgentArtifact, AgentArtifact],
            *,
            source_binding_digest: str,
        ) -> None:
            if claim.node_path == "second":
                before = len(reads)
                writer_transaction(connection).before_commit(
                    lambda: observed.append((before, len(reads) - before))
                )
            await super().publish(
                connection,
                claim,
                artifacts,
                source_binding_digest=source_binding_digest,
            )

    async with running_scenario(
        storage_dir,
        api_capture,
        preparer,
        records=MeasuredRecords,
        storage=MeasuredStorage,
    ) as scenario:
        output = await scenario.execute(body, {"text": "value"}, {})

    assert output == {"text": "ok"}
    assert observed == [(1, 0)]
