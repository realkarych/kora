from dataclasses import dataclass
from hashlib import sha256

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
    read_draft_source,
    read_report_records,
    summary_source,
)
from kora.engine.approval_cost_totals import weakest
from kora.engine.attempt_inputs import AttemptInputsRejected
from kora.engine.report_inputs import SummarySource
from kora.engine.run_input_values import RunInputValueRejected
from kora.ir.agent_chain import AgentChain
from kora.ir.command_result import CommandResultValidationError
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.feedback import ReportTarget
from kora.ir.graph_json import GraphValueRejected
from kora.ir.json import JsonObject, JsonShapeError, JsonValue
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import MAX_CHAIN_INPUT_BYTES, PersonalDraft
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
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.inbox import InboxItem
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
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
        self,
        namespace_id: str,
        saved: SavedAgentRecords,
        params: JsonObject,
        draft: PersonalDraft | None = None,
        *,
        prompt_digest: str | None = None,
    ) -> None:
        summary = saved.artifacts[0]
        original = await self.storage.read_request(
            self._context(namespace_id, summary), saved.request()
        )
        graph = original.get("graph")
        rendered = original.get("rendered")
        config = original.get("config")
        bindings: list[JsonValue] = [
            {
                "name": "data",
                "source": "run_parameter",
                "run_id": summary.run_id,
                "path": [],
            }
        ]
        if draft is not None:
            bindings.append(draft.binding())
        chain = saved.successor
        if isinstance(chain, AgentChain):
            expected = chain.producer_config if draft is None else chain.consumer_config
            if not isinstance(config, dict) or canonical_bytes(config) != expected:
                raise RunResultUnavailable()
        if (
            original.get("run_id") != summary.run_id
            or original.get("attempt_id") != summary.attempt_id
            or original.get("node_path") != saved.target["node_path"]
            or not isinstance(graph, dict)
            or graph.get("version_id") != saved.target["graph_version_id"]
            or graph.get("contract_digest") != saved.target["execution_contract_digest"]
            or original.get("input_bindings") != bindings
            or original.get("render_profile") != "kora.literal-json.v1"
            or not isinstance(config, dict)
            or not isinstance(prompt := config.get("prompt"), str)
            or (
                prompt_digest is not None
                and sha256(prompt.encode()).hexdigest() != prompt_digest
            )
            or not isinstance(rendered, dict)
            or rendered.get("prompt")
            != (
                draft.rendered(prompt, params)
                if draft is not None
                else prompt
                + "\n\nInput data (JSON)\n"
                + canonical_bytes(params).decode("utf-8")
            )
        ):
            raise RunResultUnavailable()

    async def _report_request(
        self,
        namespace_id: str,
        records: tuple[SavedAgentRecords, ...],
        source: SummarySource,
    ) -> tuple[ReportRequest, tuple[UsageRow, ...]]:
        usage: list[UsageRow] = []
        summaries: dict[str, JsonObject] = {}
        pairs = zip(source.inputs, records, strict=True)
        for item, saved in sorted(pairs, key=lambda pair: pair[0].name):
            await self._check_input(namespace_id, saved, source.params)
            summary, session = saved.artifacts
            usage.extend(saved.usage(await self._load(namespace_id, session)))
            summaries[item.name] = await self._load(namespace_id, summary)
        return ReportRequest(source, summaries), tuple(usage)

    async def _draft(
        self, namespace_id: str, saved: SavedAgentRecords, source: SummarySource
    ) -> tuple[PersonalDraft, tuple[UsageRow, ...]]:
        summary, session = saved.artifacts
        if summary.size > MAX_CHAIN_INPUT_BYTES:
            raise RunResultUnavailable()
        await self._check_input(namespace_id, saved, source.params)
        usage = saved.usage(await self._load(namespace_id, session))
        draft = PersonalDraft(
            source.run_id,
            source.graph_version_id,
            source.node_path,
            source.params,
            source.inputs[0],
            await self._load(namespace_id, summary),
        )
        draft.data(source.params)
        return draft, usage

    async def prepare_draft(
        self, claim: WorkerClaim, descriptor: ClaimRequestDescriptor | None = None
    ) -> tuple[PersonalDraft, SummarySource]:
        try:
            async with self.database.read_snapshot() as connection:
                saved, source = await read_draft_source(
                    connection, claim, self.rules, descriptor
                )
            if (
                not isinstance(saved.successor, AgentChain)
                or canonical_bytes(claim.resolved_config)
                != saved.successor.consumer_config
                or source.bindings() != claim.input_bindings
                or source.graph_version_id != claim.execution_context.graph_version_id
                or saved.target["execution_contract_digest"]
                != claim.execution_context.execution_contract_digest
                or canonical_bytes(source.params) != canonical_bytes(claim.params)
            ):
                raise RunResultUnavailable()
            draft, _ = await self._draft(claim.namespace_id, saved, source)
            return draft, source
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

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
                if not saved or not isinstance(saved[0].successor, ReportTarget):
                    raise RunResultUnavailable()
                source = await summary_source(
                    connection, claim.namespace_id, claim.run_id, saved
                )
            request, _ = await self._report_request(claim.namespace_id, saved, source)
            return request
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def evaluation_result(
        self,
        connection: AsyncConnection,
        namespace_id: str,
        run_id: str,
        params: JsonObject,
        prompt_digest: str,
    ) -> tuple[RunResult, AgentArtifact, AgentArtifact] | None:
        if self.team_namespace != namespace_id:
            raise RunResultUnavailable()
        try:
            records = await read_agent_records(
                connection, namespace_id, run_id, self.rules
            )
            if not records:
                return None
            saved = records[0]
            if len(records) != 1 or saved.successor is not None:
                raise RunResultUnavailable()
            await self._check_input(
                namespace_id, saved, params, prompt_digest=prompt_digest
            )
            summary, session = saved.artifacts
            usage = saved.usage(await self._load(namespace_id, session))
            result = RunResult(
                run_id="run_" + run_id,
                graph_version_id="gv_"
                + required_text(saved.target["graph_version_id"]),
                node_path=required_text(saved.target["node_path"]),
                attempt_id="att_" + summary.attempt_id,
                status="succeeded",
                output=OpaqueObject(await self._load(namespace_id, summary)),
                usage=usage,
                usage_coverage=saved.coverage,
            )
            return result, summary, session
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
                records = await read_agent_records(
                    connection,
                    namespace_id,
                    run_id,
                    self.rules,
                    running=reviewing is not None,
                )
                if not records:
                    return None
                saved = records[0]
                if self.team_namespace is not None and saved.successor is not None:
                    raise RunResultUnavailable()
                draft_source = (
                    await summary_source(connection, namespace_id, run_id, records[:1])
                    if isinstance(saved.successor, AgentChain)
                    else None
                )
                report = (
                    await read_report_records(
                        connection, namespace_id, run_id, records, self.rules
                    )
                    if isinstance(saved.successor, ReportTarget)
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
            if report is None:
                earlier: tuple[UsageRow, ...] = ()
                if draft_source is not None:
                    draft, earlier = await self._draft(
                        namespace_id, saved, draft_source
                    )
                    saved = records[1]
                    summary, session = saved.artifacts
                    await self._check_input(
                        namespace_id, saved, draft_source.params, draft
                    )
                usage = earlier + saved.usage(await self._load(namespace_id, session))
                output = await self._load(namespace_id, summary)
                node_path = required_text(saved.target["node_path"])
                attempt_id = summary.attempt_id
            else:
                request, usage = await self._report_request(
                    namespace_id, records, report.source
                )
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
                attempt_id="att_" + attempt_id,
                status="succeeded",
                output=OpaqueObject(output),
                usage=usage,
                usage_coverage=_coverage(records, attempt_id),
            )
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())


def _coverage(records: tuple[SavedAgentRecords, ...], attempt_id: str) -> UsageCoverage:
    left = records[0].coverage
    if len(records) == 1:
        return left
    right = records[1].coverage
    if left.observation_id is None and right.observation_id is None:
        return left
    return UsageCoverage(
        version=1,
        observation_id=(
            "chain-" if isinstance(records[0].successor, AgentChain) else "report-"
        )
        + attempt_id,
        observation_sequence=0,
        completeness=weakest(left.completeness, right.completeness),
        observed_at=min(left.observed_at, right.observed_at)
        if left.observed_at is not None and right.observed_at is not None
        else None,
        observation_gap=left.observation_gap or right.observation_gap,
        attribution_gap=left.attribution_gap or right.attribution_gap,
    )


_READ_FAILURES = (
    AgentArtifactError,
    AgentRecordsRefused,
    FirstAgentMismatch,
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
