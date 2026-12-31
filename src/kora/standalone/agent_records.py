from dataclasses import dataclass, replace
from hashlib import sha256

from pydantic import MISSING, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_limits import IDENTITY
from kora.api.run_result_route import RunResultUnavailable
from kora.db.connection import Database, DatabaseClosedError, DatabaseSnapshotRejected
from kora.db.cost_reads import CostReadRefused, required_text
from kora.db.identifiers import IdentifierGenerator
from kora.db.retention import RetentionSnapshotError
from kora.db.retention_reads import read_payload_retentions
from kora.db.run_revisions import RevisionUnavailable, read_revision
from kora.engine.agent_records import (
    AgentArtifact,
    AgentPayloadMissing,
    AgentPublication,
    AgentRecordRules,
    AgentRecordsRefused,
    DagRecords,
    SavedAgentRecords,
    branch_output,
    publish_agent_records,
    read_agent_records,
    read_dag,
    read_draft_source,
    read_report_records,
    summary_source,
)
from kora.engine.approval_cost_totals import weakest
from kora.engine.attempt_inputs import AttemptInputsRejected
from kora.engine.fan_out import unseen
from kora.engine.personal_publication import (
    record_simulation,
    saved_action,
    simulation_target,
)
from kora.engine.personal_signals import signal_output
from kora.engine.quote_evidence import QuotePayloadMissing
from kora.engine.report_inputs import BranchValue, MissingSelection, SummarySource
from kora.engine.run_input_values import RunInputValueRejected
from kora.ir.agent_chain import AgentChain
from kora.ir.agent_workspace import (
    RepositoryGrant,
    authorize_command,
    commit_id,
    repository_request,
    trusted_command,
)
from kora.ir.checked_review import QuoteUnavailable
from kora.ir.command_result import CommandResultValidationError
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.feedback import ReportTarget
from kora.ir.graph_json import GraphValueRejected
from kora.ir.json import JsonObject, JsonShapeError, JsonValue
from kora.ir.personal_dag import personal_extension
from kora.ir.personal_extensions import PublicationSpec, Signal, StateFilter
from kora.ir.structured_output import same_descriptor
from kora.ir.transforms import InvalidTransform
from kora.ir.vcs_ref import VcsRefValidationError, parse_vcs_ref
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.action_status import DryRunAction, PublicationAction
from kora.models.first_agent import MAX_CHAIN_INPUT_BYTES, NamedInputs, PersonalDraft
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
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone.agent_artifacts import AgentArtifactError, AgentArtifacts
from kora.standalone.feedback_report import FeedbackInvalid
from kora.standalone.personal_diagnostics import ArtifactIssue, log_artifact_issue
from kora.standalone.personal_publication import publication_receipt, simulation_action
from kora.standalone.report_result import ReportRequest, command_receipt


def _summaries(
    source: SummarySource, results: dict[str, JsonObject]
) -> dict[str, JsonObject]:
    workspace = (source.config or {}).get("workspace")
    change = (
        isinstance(workspace, dict) and workspace.get("from_ref") == "inputs.change"
    )
    values: dict[str, JsonObject] = {}
    for item in source.inputs:
        key = (
            item.version_id
            if item.name == "change" and (change or source.patch_sha256 is not None)
            else item.node_path
        )
        if key not in results:
            raise RunResultUnavailable()
        values[item.name] = results[key]
    return values


class SelectionUnavailable(RunResultUnavailable):
    def __init__(self, failure: MissingSelection) -> None:
        self.diagnosis = failure.diagnosis
        super().__init__()


def _sealed_prompt(
    original: JsonObject, expected: str, revision: str | None = None
) -> bool:
    config = original.get("config")
    repository = repository_request(config) if isinstance(config, dict) else None
    return same_descriptor(
        original.get("rendered"),
        {
            "prompt": expected,
            "system_prompt_append": None,
            "workspace_revision": revision if repository is not None else None,
        },
    )


def _sealed_inputs(
    original: JsonObject,
    prompt: str,
    inputs: NamedInputs,
    parameter: str | None,
    *,
    legacy_report: bool,
    revision: str | None = None,
) -> bool:
    bindings = original.get("input_bindings")
    if not legacy_report and same_descriptor(bindings, inputs.descriptors):
        expected = inputs.rendered(prompt)
    else:
        binding: JsonObject = {
            "source": "run_parameter",
            "run_id": inputs.run_id,
            "path": [],
        }
        if (
            parameter is None
            or not same_descriptor(inputs.bindings, {parameter: binding})
            or not same_descriptor(bindings, [{"name": parameter, **binding}])
        ):
            return False
        expected = (
            prompt + "\n\nInput data (JSON)\n" + canonical_bytes(inputs.params).decode()
        )
    return _sealed_prompt(original, expected, revision)


@dataclass(frozen=True, slots=True)
class AgentRecords:
    database: Database
    storage: AgentArtifacts
    clock: Clock
    identifiers: IdentifierGenerator
    team_namespace: str | None = None
    local_team: bool = False
    projects: tuple[RepositoryGrant, ...] = ()

    @property
    def rules(self) -> AgentRecordRules:
        return AgentRecordRules(
            IDENTITY, source_digest, self.team_namespace, self.local_team
        )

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
            spec = personal_extension(dict(claim.resolved_config))
            if (
                self.team_namespace is None
                and isinstance(spec, PublicationSpec)
                and spec.mode == "dry_run"
            ):
                if artifacts[0].payload is None:
                    raise AgentRecordsRefused()
                _, node_id = await simulation_target(
                    connection,
                    claim.namespace_id,
                    claim.run_id,
                    claim.node_path,
                    claim.attempt_id,
                )
                action = simulation_action(
                    claim.run_id, node_id, claim.node_path, artifacts[0].payload
                )
                await record_simulation(
                    connection,
                    claim.run_id,
                    node_id,
                    claim.attempt_id,
                    action,
                    self.clock.now(),
                )
        except (AgentRecordsRefused, PersonalResultError):
            raise_safe(RunResultUnavailable())

    def _context(self, namespace_id: str, item: AgentArtifact) -> ProtocolContext:
        return self._protocol(namespace_id, item.run_id, item.attempt_id)

    def _protocol(
        self, namespace_id: str, run_id: str, attempt_id: str
    ) -> ProtocolContext:
        diagnostics = current_diagnostics()
        if diagnostics is None:
            raise RunResultUnavailable()
        return ProtocolContext(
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

    async def stage_trace(
        self, claim: WorkerClaim, request: ClaimRequestDescriptor, payload: bytes
    ) -> ContentRef:
        try:
            ctx = self._protocol(claim.namespace_id, claim.run_id, claim.attempt_id)
            await self.storage.read_request(ctx, request)
            return await self.storage.save_trace(ctx, claim, payload)
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def trace_range(
        self,
        namespace_id: str,
        run_id: str,
        attempt_id: str,
        content: ContentRef,
        offset: int,
        length: int,
    ) -> bytes:
        try:
            ctx = self._protocol(namespace_id, run_id, attempt_id)
            return await self.storage.trace_range(ctx, content, offset, length)
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def trace_request(
        self,
        namespace_id: str,
        run_id: str,
        attempt_id: str,
        descriptor: ClaimRequestDescriptor,
    ) -> JsonObject:
        try:
            return await self.storage.read_request(
                self._protocol(namespace_id, run_id, attempt_id), descriptor
            )
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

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
        revision = None
        if (
            isinstance(config, dict)
            and (repo := repository_request(config)) is not None
        ):
            async with self.database.read_snapshot() as reader:
                revision = await read_revision(
                    reader, summary.run_id, repo.repo, repo.rev
                )
            if revision is None:
                if not commit_id(repo.rev):
                    raise RunResultUnavailable()
                revision = repo.rev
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
            or not _sealed_prompt(
                original,
                draft.rendered(prompt, params)
                if draft is not None
                else prompt
                + "\n\nInput data (JSON)\n"
                + canonical_bytes(params).decode("utf-8"),
                revision,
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

    def _named(
        self, source: SummarySource, outputs: dict[str, JsonObject]
    ) -> NamedInputs:
        values = source.resolve(_summaries(source, outputs))
        return NamedInputs(
            source.run_id,
            source.graph_version_id,
            source.node_path,
            source.params,
            source.bindings(),
            source.descriptors(),
            values,
        )

    async def _resolve_extension(
        self, namespace: str, attempt_id: str, request: ReportRequest
    ) -> ReportRequest:
        config = request.source.config or {}
        if trusted_command(config):
            try:
                profile = authorize_command(
                    config, self.projects, team=self.team_namespace is not None
                )
            except ValueError:
                raise RunResultUnavailable() from None
            return replace(request, command=profile)
        spec = request.extension
        if isinstance(spec, StateFilter):
            items = request.source.resolve(request.summaries).get("items")
            async with self.database.read_snapshot() as reader:
                value = await unseen(
                    reader,
                    namespace,
                    request.source.run_id,
                    spec.state_key,
                    spec.key,
                    items,
                )
            return replace(request, resolved=value)
        if isinstance(spec, Signal):
            async with self.database.read_snapshot() as reader:
                value = await signal_output(reader, attempt_id, spec)
            return replace(request, resolved=value)
        if isinstance(spec, PublicationSpec):
            source = request.source
            async with self.database.read_snapshot() as reader:
                _, node_id = await simulation_target(
                    reader, namespace, source.run_id, source.node_path, attempt_id
                )
                action = await saved_action(reader, source.run_id, node_id)
            if action is None:
                return request
            if (
                action.get("destination") != spec.destination
                or action.get("step") != source.node_path
            ):
                raise RunResultUnavailable()
            if spec.mode == "live":
                live = PublicationAction.model_validate(action)
                if live.publication_status not in (
                    "published",
                    "reconciled",
                    "skipped",
                    "reused",
                ):
                    return request
                result = publication_receipt(live)
            else:
                dry = DryRunAction.model_validate(action)
                result = dry.model_dump(
                    mode="json",
                    include={"dry_run", "status", "intent_digest", "destination"},
                )
            return replace(request, resolved=result)
        return request

    async def _verified_outputs(
        self, namespace: str, snapshot: DagRecords
    ) -> tuple[dict[str, JsonObject], tuple[UsageRow, ...]]:
        results: dict[str, JsonObject] = {}
        usage: list[UsageRow] = []
        for name, saved in snapshot.records.items():
            source = snapshot.sources[name]
            summary, receipt = saved.artifacts
            original = await self.storage.read_request(
                self._context(namespace, summary), saved.request()
            )
            output = await self._load(namespace, summary)
            evidence = await self._load(namespace, receipt)
            config = source.config
            if config is None:
                raise RunResultUnavailable()
            if saved.target["kind"] == "agent":
                prompt = required_text(config.get("prompt"))
                graph = original.get("graph")
                inputs = self._named(source, results)
                if (
                    original.get("run_id") != summary.run_id
                    or original.get("attempt_id") != summary.attempt_id
                    or original.get("node_path") != name
                    or not isinstance(graph, dict)
                    or graph.get("version_id") != source.graph_version_id
                    or graph.get("contract_digest")
                    != saved.target["execution_contract_digest"]
                    or not same_descriptor(original.get("config"), config)
                    or original.get("render_profile") != "kora.literal-json.v1"
                    or not _sealed_inputs(
                        original,
                        prompt,
                        inputs,
                        snapshot.legacy_parameter,
                        revision=source.resolved_rev,
                        legacy_report=snapshot.legacy_parameter is not None
                        and len(snapshot.sources) > 1,
                    )
                ):
                    raise RunResultUnavailable()
                if summary.change is not None:
                    value = await self._load(namespace, summary.change)
                    ref = parse_vcs_ref(value)
                    repo = repository_request(config)
                    if (
                        repo is None
                        or ref.repo != repo.repo
                        or ref.base_commit != source.resolved_rev
                        or ref.branch != "kora/change/" + summary.attempt_id
                    ):
                        raise RunResultUnavailable()
                    results[required_text(summary.change.version_id)] = {
                        **value,
                        "patch_sha256": summary.change.validation_result[
                            "patch_sha256"
                        ],
                    }
                usage.extend(saved.usage(evidence))
            else:
                request = ReportRequest(
                    source,
                    _summaries(source, results),
                )
                request = await self._resolve_extension(
                    namespace, summary.attempt_id, request
                )
                revision = required_text(
                    summary.validation_result.get("script_revision")
                )
                request.verify_saved(output, revision)
                if saved.rows:
                    raise RunResultUnavailable()
                duration = evidence.get("duration_ms")
                if (
                    type(duration) is not int
                    or (
                        request.command is not None
                        and duration != output.get("duration_ms")
                    )
                    or not same_descriptor(
                        evidence, command_receipt(revision, duration)
                    )
                ):
                    raise RunResultUnavailable()
            results[name] = output
        return results, tuple(usage)

    async def _dag_inputs(
        self, claim: WorkerClaim, descriptor: ClaimRequestDescriptor | None = None
    ) -> tuple[SummarySource, dict[str, JsonObject]] | None:
        async with self.database.read_snapshot() as connection:
            snapshot = await read_dag(
                connection,
                claim.namespace_id,
                claim.run_id,
                self.rules,
                claim,
                claim.execution_context.kind,
                descriptor,
            )
        if snapshot is None:
            return None
        source = snapshot.sources[claim.node_path]
        if (
            source.graph_version_id != claim.execution_context.graph_version_id
            or not same_descriptor(dict(claim.resolved_config), source.config)
            or source.bindings() != claim.input_bindings
            or canonical_bytes(source.params) != canonical_bytes(claim.params)
        ):
            raise RunResultUnavailable()
        outputs, _ = await self._verified_outputs(claim.namespace_id, snapshot)
        staged = tuple(
            snapshot.records[name]
            .artifacts[0]
            .branch_value(name, canonical_bytes(outputs[name]))
            for name in sorted(snapshot.branch_sources & outputs.keys())
        )
        return replace(
            source,
            branch_values=staged,
            branch_pending=snapshot.branch_sources.difference(outputs),
        ), outputs

    async def read_branch_output(self, version_id: str) -> bytes:
        try:
            async with self.database.read_snapshot() as reader:
                (
                    namespace,
                    run_id,
                    attempt_id,
                    reference,
                    size,
                    digest,
                ) = await branch_output(reader, version_id)
            value = await self.storage.read(
                self._protocol(namespace, run_id, attempt_id),
                storage_ref=reference,
                size=size,
                payload_digest=digest,
                type_name="StructuredOutput",
            )
            return canonical_bytes(value)
        except _READ_FAILURES:
            return b""

    async def stage_branch_value(
        self, namespace: str, producer: str, artifact: AgentArtifact
    ) -> BranchValue:
        try:
            data = await self._load(namespace, artifact)
            return artifact.branch_value(producer, canonical_bytes(data))
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def prepare_draft(
        self, claim: WorkerClaim, descriptor: ClaimRequestDescriptor | None = None
    ) -> tuple[PersonalDraft | NamedInputs | None, SummarySource | None]:
        try:
            dag = await self._dag_inputs(claim, descriptor)
            if dag is not None:
                source, outputs = dag
                named = self._named(source, outputs)
                named.rendered(required_text(claim.resolved_config.get("prompt")))
                return named, source
            if len(claim.input_bindings) == 1:
                return None, None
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
        except MissingSelection as failure:
            raise_safe(SelectionUnavailable(failure))
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
        if self.team_namespace is not None and not self.local_team:
            raise RunResultUnavailable()
        try:
            dag = await self._dag_inputs(claim)
            if dag is not None:
                source, outputs = dag
                request = ReportRequest(
                    source,
                    _summaries(source, outputs),
                )
                if source.config and trusted_command(source.config):
                    if self.local_team:
                        request = replace(
                            request,
                            source=replace(source, resolved_rev=claim.resolved_rev),
                        )
                    return await self._resolve_extension(
                        claim.namespace_id, claim.attempt_id, request
                    )
                try:
                    request.document()
                except InvalidTransform as error:
                    if error.args == ("missing_field",):
                        log_artifact_issue(claim, ArtifactIssue.MISSING_FIELD)
                    raise
                return await self._resolve_extension(
                    claim.namespace_id, claim.attempt_id, request
                )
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
        except MissingSelection as failure:
            raise_safe(SelectionUnavailable(failure))
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def evaluation_result(
        self,
        connection: AsyncConnection,
        namespace_id: str,
        run_id: str,
        params: JsonObject,
        prompt_digest: str,
        failed_evaluation: bool = False,
    ) -> tuple[RunResult, AgentArtifact, AgentArtifact] | None:
        if self.team_namespace != namespace_id:
            raise RunResultUnavailable()
        try:
            policies = await read_payload_retentions(
                connection, namespace_id, {run_id}, for_result=True
            )
            policy = policies.get(run_id)
            if policy and policy.result_expired(self.clock.now()):
                return None
            records = await read_agent_records(
                connection,
                namespace_id,
                run_id,
                self.rules,
                failed_evaluation=failed_evaluation,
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
            if policy and policy.result_expired(self.clock.now()):
                return None
            return result, summary, session
        except (AgentPayloadMissing, QuotePayloadMissing):
            return None
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())

    async def read(self, namespace_id: str, run_id: str) -> RunResult | None:
        return await self._read(namespace_id, run_id, None)

    async def read_step(
        self, namespace_id: str, run_id: str, step: str
    ) -> RunResult | None:
        return await self._read(namespace_id, run_id, None, step)

    async def review(self, namespace_id: str, item: InboxItem) -> RunResult | None:
        if self.team_namespace != namespace_id:
            raise RunResultUnavailable()
        return await self._read(namespace_id, item.run_id[4:], item)

    async def _dag_result(
        self, namespace: str, run_id: str, snapshot: DagRecords, step: str | None
    ) -> RunResult | None:
        results, usage = await self._verified_outputs(namespace, snapshot)
        if not snapshot.sinks:
            raise RunResultUnavailable()
        name = step or snapshot.sinks[0]
        if name not in snapshot.records:
            return None
        final = snapshot.records[name].artifacts[0]
        agents = tuple(
            saved
            for saved in snapshot.records.values()
            if saved.target["kind"] == "agent"
        )
        return RunResult(
            run_id="run_" + run_id,
            graph_version_id="gv_" + snapshot.sources[name].graph_version_id,
            node_path=name,
            attempt_id="att_" + final.attempt_id,
            status="succeeded",
            output=OpaqueObject(results[name]),
            usage=usage,
            usage_coverage=_coverage(
                agents or (snapshot.records[name],), final.attempt_id
            ),
        )

    async def _read(
        self,
        namespace_id: str,
        run_id: str,
        reviewing: InboxItem | None,
        step: str | None = None,
    ) -> RunResult | None:
        try:
            async with self.database.read_snapshot() as connection:
                policies = await read_payload_retentions(
                    connection, namespace_id, {run_id}, for_result=True
                )
                policy = policies.get(run_id)
                if policy and policy.result_expired(self.clock.now()):
                    return None
                snapshot = await read_dag(connection, namespace_id, run_id, self.rules)
                records = (
                    ()
                    if snapshot is not None
                    else await read_agent_records(
                        connection,
                        namespace_id,
                        run_id,
                        self.rules,
                        running=reviewing is not None,
                    )
                )
                successor = records[0].successor if records else None
                if (
                    self.team_namespace is not None
                    and not self.local_team
                    and successor is not None
                ):
                    raise RunResultUnavailable()
                draft_source = (
                    await summary_source(connection, namespace_id, run_id, records[:1])
                    if isinstance(successor, AgentChain)
                    else None
                )
                report = (
                    await read_report_records(
                        connection, namespace_id, run_id, records, self.rules
                    )
                    if isinstance(successor, ReportTarget)
                    else None
                )
            if policy and policy.result_expired(self.clock.now()):
                return None
            if snapshot is not None:
                result = await self._dag_result(namespace_id, run_id, snapshot, step)
                if policy and policy.result_expired(self.clock.now()):
                    return None
                return result
            if not records:
                return None
            saved = records[0]
            summary, session = saved.artifacts
            if summary.facts is not None:
                await self._check_input(
                    namespace_id,
                    saved,
                    {"message": summary.facts.message},
                    prompt_digest=summary.facts.proof.prompt_digest,
                )
            if reviewing is not None and (
                (
                    reviewing.proof is not MISSING
                    and (
                        summary.facts is None or summary.facts.proof != reviewing.proof
                    )
                )
                or (reviewing.proof is MISSING and summary.facts is not None)
                or summary.version_id != reviewing.result_id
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
                receipt = await self._load(namespace_id, report.receipt)
                duration = receipt.get("duration_ms")
                revision = required_text(
                    report.report.validation_result.get("script_revision")
                )
                if report.source.topics is None:
                    request.verify(output)
                else:
                    request.verify_saved(output, revision)
                if type(duration) is not int or not same_descriptor(
                    receipt, command_receipt(revision, duration)
                ):
                    raise RunResultUnavailable()
                node_path = report.source.node_path
                attempt_id = report.report.attempt_id
            if step and step != node_path:
                selected = next(
                    (
                        record
                        for record in records
                        if record.target["node_path"] == step
                    ),
                    None,
                )
                if selected is None:
                    return None
                artifact = selected.artifacts[0]
                output = await self._load(namespace_id, artifact)
                node_path = step
                attempt_id = artifact.attempt_id
            result = RunResult(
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
            if policy and policy.result_expired(self.clock.now()):
                return None
            return result
        except (AgentPayloadMissing, QuotePayloadMissing):
            return None
        except _READ_FAILURES:
            raise_safe(RunResultUnavailable())


def _coverage(records: tuple[SavedAgentRecords, ...], attempt_id: str) -> UsageCoverage:
    coverage = records[0].coverage
    for saved in records[1:]:
        right = saved.coverage
        if coverage.observation_id is None and right.observation_id is None:
            continue
        coverage = UsageCoverage(
            version=1,
            observation_id=(
                "chain-" if isinstance(records[0].successor, AgentChain) else "report-"
            )
            + attempt_id,
            observation_sequence=0,
            completeness=weakest(coverage.completeness, right.completeness),
            observed_at=min(coverage.observed_at, right.observed_at)
            if coverage.observed_at is not None and right.observed_at is not None
            else None,
            observation_gap=coverage.observation_gap or right.observation_gap,
            attribution_gap=coverage.attribution_gap or right.attribution_gap,
        )
    return coverage


_READ_FAILURES = (
    RevisionUnavailable,
    VcsRefValidationError,
    RetentionSnapshotError,
    InvalidTransform,
    AgentArtifactError,
    AgentRecordsRefused,
    QuoteUnavailable,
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
