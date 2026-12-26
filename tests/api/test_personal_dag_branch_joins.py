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
        "find", inputs=[Input("p", PARAMS)],
        op=Project([Copy("ids", "p.ids")]), output_schema=Ids,
    )
    link = node.transform(
        "link", inputs=[Input("m", find.output)],
        op=Project([Constant("text", "linked")]), output_schema=Note,
    )
    witness = node.transform(
        "witness", inputs=[Input("m", find.output)],
        op=Project([Constant("text", "observed")]), output_schema=Note,
    )
    review = node.transform(
        "review", inputs=[Input("m", find.output)],
        op=Project([Constant("text", "reviewed")]), output_schema=Note,
    )
    branch(
        "choose", inputs=[Input("m", find.output)], when="size(inputs.m.ids) == 1",
        then=(link, witness), otherwise=review,
    )
    confirm = node.transform(
        "confirm", inputs=[Input("r", review.output)],
        op=Project([Copy("text", "r.text")]), output_schema=Note,
    )
    audit = node.transform(
        "audit", trigger_rule=TriggerRule.ONE_SUCCESS,
        inputs=[
            Input("a", optional(select(link.output, "text"))),
            Input("b", optional(confirm.output)),
        ],
        op=Project([Coalesce("text", ["a", "b.text"])]), output_schema=Note,
    )
    """

    output = await scenario.execute(body, {"ids": ["A"]}, {})

    assert output == {"text": "linked"}
    assert scenario.states["audit"] == scenario.states["witness"] == "succeeded"
    assert scenario.states["review"] == scenario.states["confirm"] == "skipped"


@pytest.mark.asyncio
async def test_branch_aliases_share_one_verified_read_before_writer(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    aliases = ", ".join(
        f'Input("{port}{index}", {port}.output)'
        for port in ("first", "second")
        for index in range(16)
    )
    body = """
    first = node.transform(
        "first", inputs=[Input("p", PARAMS)],
        op=Project([Copy("text", "p.text")]), output_schema=Note,
    )
    second = node.transform(
        "second", inputs=[Input("f", first.output)],
        op=Project([Copy("text", "f.text")]), output_schema=Note,
    )
    link = node.transform(
        "link", inputs=[Input("s", second.output)],
        op=Project([Constant("text", "ok")]), output_schema=Note,
    )
    review = node.transform(
        "review", inputs=[Input("s", second.output)],
        op=Project([Constant("text", "review")]), output_schema=Note,
    )
    branch(
        "test", inputs=[ALIASES], when="inputs.first0.text == inputs.second15.text",
        then=link, otherwise=review,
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
