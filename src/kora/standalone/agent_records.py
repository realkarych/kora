from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_limits import IDENTITY
from kora.api.run_result_route import RunResultUnavailable
from kora.db.connection import Database, DatabaseClosedError, DatabaseSnapshotRejected
from kora.db.cost_reads import CostReadRefused, required_text
from kora.db.identifiers import IdentifierGenerator
from kora.engine.agent_records import (
    AgentArtifact,
    AgentPublication,
    AgentRecordRules,
    AgentRecordsRefused,
    publish_agent_records,
    read_agent_records,
)
from kora.ir.graph_json import GraphValueRejected
from kora.ir.json import JsonObject
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RunResult
from kora.models.worker_claims import WorkerClaim
from kora.observability import current_diagnostics
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal_result import (
    PersonalResultError,
    source_digest,
)
from kora.plugins.storage.local import COMPONENT
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.time import Clock
from kora.standalone.agent_artifacts import AgentArtifactError, AgentArtifacts

_RULES = AgentRecordRules(IDENTITY, source_digest)


@dataclass(frozen=True, slots=True)
class AgentRecords:
    database: Database
    storage: AgentArtifacts
    clock: Clock
    identifiers: IdentifierGenerator

    async def publish(
        self,
        connection: AsyncConnection,
        claim: WorkerClaim,
        artifacts: tuple[AgentArtifact, AgentArtifact],
        *,
        source_binding_digest: str,
    ) -> None:
        publication = AgentPublication(
            claim=claim,
            graph_version_id=claim.execution_context.graph_version_id,
            execution_contract_digest=claim.execution_context.execution_contract_digest,
            price_table_id=claim.price_table_id,
            output_contract=claim.output_contract,
            source_binding_digest=source_binding_digest,
        )
        try:
            await publish_agent_records(
                connection, publication, artifacts, _RULES, self.clock, self.identifiers
            )
        except (AgentRecordsRefused, PersonalResultError):
            raise_safe(RunResultUnavailable())

    async def read(self, namespace_id: str, run_id: str) -> RunResult | None:
        try:
            async with self.database.read_snapshot() as connection:
                saved = await read_agent_records(
                    connection, namespace_id, run_id, _RULES
                )
            if saved is None:
                return None
            attempt_id = required_text(saved.target["attempt_id"])
            diagnostics = current_diagnostics()
            if diagnostics is None:
                raise RunResultUnavailable()
            ctx = ProtocolContext(
                namespace_id=namespace_id,
                run_id=run_id,
                attempt_id=attempt_id,
                logger=diagnostics.logger(COMPONENT),
                clock=self.clock,
                activity=NoActivity(),
                secrets=None,
                secret_admission=None,
                request_digest=None,
                deadline=None,
            )

            async def load(item: AgentArtifact) -> JsonObject:
                return await self.storage.read(
                    ctx,
                    storage_ref=item.storage_ref,
                    size=item.size,
                    payload_digest=item.payload_digest,
                    type_name=item.type_name,
                )

            summary, session = saved.artifacts
            usage = saved.usage(await load(session))
            return RunResult(
                run_id="run_" + run_id,
                graph_version_id="gv_"
                + required_text(saved.target["graph_version_id"]),
                node_path=required_text(saved.target["node_path"]),
                attempt_id=attempt_id,
                status="succeeded",
                output=OpaqueObject(await load(summary)),
                usage=usage,
                usage_coverage=saved.coverage,
            )
        except (
            AgentArtifactError,
            AgentRecordsRefused,
            KoraProtocolError,
            PersonalResultError,
            GraphValueRejected,
            CostReadRefused,
            ValidationError,
            DatabaseClosedError,
            DatabaseSnapshotRejected,
            SQLAlchemyError,
            OSError,
        ):
            raise_safe(RunResultUnavailable())
