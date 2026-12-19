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
    SavedAgentRecords,
    publish_agent_records,
    read_agent_records,
    read_report_records,
    report_source,
)
from kora.engine.attempt_inputs import AttemptInputsRejected
from kora.engine.run_input_values import RunInputValueRejected
from kora.ir.command_result import CommandResultValidationError
from kora.ir.graph_json import GraphValueRejected
from kora.ir.json import JsonObject, JsonShapeError
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import canonical_bytes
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
from kora.protocols.inbox import InboxItem
from kora.protocols.time import Clock
from kora.standalone.agent_artifacts import AgentArtifactError, AgentArtifacts
from kora.standalone.feedback_report import FeedbackInvalid
from kora.standalone.report_result import ReportRequest, command_receipt


@dataclass(frozen=True, slots=True)
class AgentRecords:
    database: Database
    storage: AgentArtifacts
    clock: Clock
    identifiers: IdentifierGenerator
    team_namespace: str | None = None

    @property
    def rules(self) -> AgentRecordRules:
        return AgentRecordRules(IDENTITY, source_digest, self.team_namespace)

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
            kind=claim.execution_context.kind,
            graph_version_id=claim.execution_context.graph_version_id,
            execution_contract_digest=claim.execution_context.execution_contract_digest,
            price_table_id=claim.price_table_id,
            output_contract=claim.output_contract,
            source_binding_digest=source_binding_digest,
        )
        try:
            await publish_agent_records(
                connection,
                publication,
                artifacts,
                self.rules,
                self.clock,
                self.identifiers,
            )
        except (AgentRecordsRefused, PersonalResultError):
            raise_safe(RunResultUnavailable())

    def _context(self, namespace_id: str, item: AgentArtifact) -> ProtocolContext:
        diagnostics = current_diagnostics()
        if diagnostics is None:
            raise RunResultUnavailable()
        return ProtocolContext(
            namespace_id=namespace_id,
            run_id=item.run_id,
            attempt_id=item.attempt_id,
            logger=diagnostics.logger(COMPONENT),
            clock=self.clock,
            activity=NoActivity(),
            secrets=None,
            secret_admission=None,
            request_digest=None,
            deadline=None,
        )

    async def _load(self, namespace_id: str, item: AgentArtifact) -> JsonObject:
        return await self.storage.read(
            self._context(namespace_id, item),
            storage_ref=item.storage_ref,
            size=item.size,
            payload_digest=item.payload_digest,
            type_name=item.type_name,
        )

    async def _check_input(
        self, namespace_id: str, saved: SavedAgentRecords, params: JsonObject
    ) -> None:
        summary = saved.artifacts[0]
        original = await self.storage.read_request(
            self._context(namespace_id, summary), saved.request()
        )
        rendered = original.get("rendered")
        config = original.get("config")
        if (
            original.get("run_id") != summary.run_id
            or original.get("attempt_id") != summary.attempt_id
            or original.get("render_profile") != "kora.literal-json.v1"
            or not isinstance(config, dict)
            or not isinstance(prompt := config.get("prompt"), str)
            or not isinstance(rendered, dict)
            or rendered.get("prompt")
            != prompt
            + "\n\nInput data (JSON)\n"
            + canonical_bytes(params).decode("utf-8")
        ):
            raise RunResultUnavailable()

    async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
        if self.team_namespace is not None:
            raise RunResultUnavailable()
        try:
            async with self.database.read_snapshot() as connection:
                saved = await read_agent_records(
                    connection,
                    claim.namespace_id,
                    claim.run_id,
                    self.rules,
                    running=True,
                )
                if saved is None:
                    raise RunResultUnavailable()
                source = await report_source(
                    connection, claim.namespace_id, claim.run_id, saved
                )
            await self._check_input(claim.namespace_id, saved, source.params)
            summary, session = saved.artifacts
            saved.usage(await self._load(claim.namespace_id, session))
            return ReportRequest(source, await self._load(claim.namespace_id, summary))
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def read(self, namespace_id: str, run_id: str) -> RunResult | None:
        return await self._read(namespace_id, run_id, None)

    async def review(self, namespace_id: str, item: InboxItem) -> RunResult | None:
        if self.team_namespace != namespace_id:
            raise RunResultUnavailable()
        return await self._read(namespace_id, item.run_id[4:], item)

    async def _read(
        self, namespace_id: str, run_id: str, reviewing: InboxItem | None
    ) -> RunResult | None:
        try:
            async with self.database.read_snapshot() as connection:
                saved = await read_agent_records(
                    connection,
                    namespace_id,
                    run_id,
                    self.rules,
                    running=reviewing is not None,
                )
                if saved is None:
                    return None
                if self.team_namespace is not None and saved.report_target is not None:
                    raise RunResultUnavailable()
                report = (
                    await read_report_records(
                        connection, namespace_id, run_id, saved, self.rules
                    )
                    if saved.report_target is not None
                    else None
                )
            summary, session = saved.artifacts
            if reviewing is not None and (
                summary.version_id != reviewing.result_id
                or session.version_id != reviewing.session_id
                or summary.digest != reviewing.result_digest
                or session.digest != reviewing.session_digest
                or summary.attempt_id != reviewing.attempt_id
                or summary.contract_digest != reviewing.schema_digest
                or summary.validation_result.get("source_binding_digest")
                != reviewing.source_digest
            ):
                raise RunResultUnavailable()
            usage = saved.usage(await self._load(namespace_id, session))
            output = await self._load(namespace_id, summary)
            node_path = required_text(saved.target["node_path"])
            attempt_id = summary.attempt_id
            if report is not None:
                await self._check_input(namespace_id, saved, report.source.params)
                request = ReportRequest(report.source, output)
                output = await self._load(namespace_id, report.report)
                request.verify(output)
                receipt = await self._load(namespace_id, report.receipt)
                duration = receipt.get("duration_ms")
                revision = required_text(
                    report.report.validation_result.get("script_revision")
                )
                if type(duration) is not int or not same_descriptor(
                    receipt, command_receipt(revision, duration)
                ):
                    raise RunResultUnavailable()
                node_path = report.source.node_path
                attempt_id = report.report.attempt_id
            return RunResult(
                run_id="run_" + run_id,
                graph_version_id="gv_"
                + required_text(saved.target["graph_version_id"]),
                node_path=node_path,
                attempt_id=attempt_id,
                status="succeeded",
                output=OpaqueObject(output),
                usage=usage,
                usage_coverage=saved.coverage,
            )
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())


_READ_FAILURES = (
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
    FeedbackInvalid,
    JsonShapeError,
    CommandResultValidationError,
    AttemptInputsRejected,
    RunInputValueRejected,
)
