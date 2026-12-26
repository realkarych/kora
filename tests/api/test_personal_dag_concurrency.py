import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.tables import artifact_version, node_instance
from kora.db.transactions import (
    WriterTransaction,
    WriterTransactionError,
    writer_transaction,
)
from kora.engine.agent_records import AgentArtifact
from kora.engine.report_inputs import BranchValue
from kora.ir.json import parse_json_object
from kora.models.worker_claims import WorkerClaim
from kora.standalone.agent_records import AgentRecords
from kora.standalone.report_result import ReportRequest
from tests.api.personal_dag_support import (
    api_capture,
    preparer,
    running_scenario,
    storage_dir,
)

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("early", "late"), [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("count", [1, 16])
async def test_two_slot_branch_consumes_sibling_published_after_staging(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    early: str,
    late: str,
    count: int,
) -> None:
    aliases = ", ".join(
        f'Input("{name}{index}", {name}.output)'
        for name in ("a", "b")
        for index in range(count)
    )
    body = """
    a = node.transform(
        "a", inputs=[Input("p", PARAMS)],
        op=Project([Copy("text", "p.a")]), output_schema=Note,
    )
    b = node.transform(
        "b", inputs=[Input("p", PARAMS)],
        op=Project([Copy("text", "p.b")]), output_schema=Note,
    )
    link = node.transform(
        "link", inputs=[Input("s", b.output)],
        op=Project([Constant("text", "ok")]), output_schema=Note,
    )
    review = node.transform(
        "review", inputs=[Input("s", b.output)],
        op=Project([Constant("text", "review")]), output_schema=Note,
    )
    branch(
        "route", inputs=[ALIASES],
        when="inputs.a0.text == 'left' && inputs.b15.text == 'right'",
        then=link, otherwise=review,
    )
    """.replace("ALIASES", aliases).replace("inputs.b15", f"inputs.b{count - 1}")
    claimed = asyncio.Barrier(2)
    first_staged = asyncio.Event()
    ready = asyncio.Barrier(2)
    committed = asyncio.Event()
    prepared: set[str] = set()
    staged: dict[str, tuple[BranchValue, ...]] = {}
    transactions: list[WriterTransaction] = []
    publications: list[str] = []
    commits: list[str] = []
    loaded: list[str] = []

    async def before_execute(claim: WorkerClaim) -> None:
        if claim.node_path in (early, late) and await claimed.wait() == 1:
            await first_staged.wait()

    class SimultaneousRecords(AgentRecords):
        async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
            request = await super().prepare_report(claim)
            name = claim.node_path
            if name in (early, late) and name in prepared:
                staged[name] = request.source.branch_values
                first_staged.set()
                await ready.wait()
                if name == late:
                    await committed.wait()
            prepared.add(name)
            return request

        async def stage_branch_value(
            self, namespace: str, producer: str, artifact: AgentArtifact
        ) -> BranchValue:
            with pytest.raises(WriterTransactionError):
                transactions[-1].require_active()
            loaded.append(producer)
            return await super().stage_branch_value(namespace, producer, artifact)

        async def publish(
            self,
            connection: AsyncConnection,
            claim: WorkerClaim,
            artifacts: tuple[AgentArtifact, AgentArtifact],
            *,
            source_binding_digest: str,
        ) -> None:
            name = claim.node_path
            transaction = writer_transaction(connection)
            transactions.append(transaction)
            publications.append(name)
            transaction.before_commit(lambda: commits.append(name))
            if name == early:
                transaction.before_commit(committed.set)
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
        records=SimultaneousRecords,
        slots=2,
        before_execute=before_execute,
    ) as active:
        output = await active.execute(body, {"a": "left", "b": "right"}, {})
        async with active.database.read_transaction() as reader:
            stored_versions = await reader.scalar(
                select(node_instance.c.consumed_versions).where(
                    node_instance.c.run_id == active.run_id[4:],
                    node_instance.c.node_path == "route",
                )
            )

            outputs = {
                row.node_path: row.id
                for row in await reader.execute(
                    select(node_instance.c.node_path, artifact_version.c.id)
                    .join(
                        artifact_version,
                        artifact_version.c.node_instance_id == node_instance.c.id,
                    )
                    .where(
                        node_instance.c.run_id == active.run_id[4:],
                        artifact_version.c.output_name == "output",
                    )
                )
            }
        versions = parse_json_object(stored_versions)

    assert staged == {"a": (), "b": ()}
    assert publications == [early, late, late, "link"]
    assert commits == [early, late, "link"]
    assert loaded == [early]
    assert output == {"text": "ok"}
    assert active.states["route"] == "succeeded"
    assert active.states["review"] == "skipped"
    assert versions == {
        f"{name}{index}": outputs[name] for name in ("a", "b") for index in range(count)
    }
