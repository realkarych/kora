import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Self, cast

from kora.db.completion import complete, finish_releasing
from kora.engine.agent_records import AgentArtifact as AgentArtifact
from kora.engine.agent_records import ArtifactValidationError
from kora.ir.agent_session import (
    AgentSession,
    AgentSessionValidationError,
)
from kora.ir.agent_session import checked_payload as checked_agent_session
from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.agent_workspace import commit_id, repository_request
from kora.ir.command_result import (
    CommandResult,
    CommandResultValidationError,
)
from kora.ir.command_result import checked_payload as checked_command_result
from kora.ir.graph_json import (
    GraphValueRejected,
    ObjectReader,
    TextBudget,
    render_object,
)
from kora.ir.json import JsonObject
from kora.ir.parameter_issue import ParameterRule
from kora.ir.standard_output_preparation import StandardOutputInput
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output,
    same_descriptor,
)
from kora.ir.structured_output import checked_payload as checked_structured_output
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.ir.vcs_ref import (
    VcsRefValidationError,
    canonical_vcs_ref,
    checked_projection,
    parse_vcs_ref,
    parse_vcs_ref_json,
)
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.team_http_worker import WorkerPatch
from kora.models.worker_claims import WorkerClaim
from kora.plugins.artifact_type.agent_session import AgentSessionArtifactType
from kora.plugins.artifact_type.command_result import CommandResultArtifactType
from kora.plugins.artifact_type.structured_output import StructuredOutputArtifactType
from kora.plugins.artifact_type.structured_output_bindings import (
    effective_behavior_bindings,
)
from kora.plugins.harness.codex.personal_result import (
    PersonalResultError,
    source_digest,
)
from kora.plugins.storage.files import random_identity
from kora.plugins.storage.local import LocalArtifactStorage, LocalStorageConfiguration
from kora.plugins.storage.receipts import IssuedMutation
from kora.protocols.artifact_type import BuiltinArtifactTypeBinding
from kora.protocols.common import ProtocolContext
from kora.protocols.effective_artifact_type import (
    EffectiveArtifactType,
    EffectiveInvalid,
    EffectiveValid,
    prepare_effective_artifact_type,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import (
    MAX_CHUNK_BYTES,
    ContentAddress,
    ContentRef,
    ManifestPart,
    MutationResult,
    PartSpec,
    PromotionArguments,
    PromotionRequest,
    StageManifest,
    StageRef,
    StageReleaseRequest,
    StageSpec,
    StageWrite,
    StorageLimits,
    StorageModel,
    StorageOperationKind,
    StorageOperationRef,
)
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_claim_wire import MAX_IMMUTABLE_BYTES
from kora.standalone.personal_harness import VERSIONS


class AgentArtifactError(ArtifactValidationError):
    def __init__(
        self,
        *,
        schema_rule: ParameterRule | None = None,
        diagnosis: ValidationDiagnosis | None = None,
    ) -> None:
        self.schema_rule = schema_rule
        super().__init__(diagnosis)


def _object(value: object) -> JsonObject:
    if type(value) is not dict:
        raise AgentArtifactError()
    return cast(JsonObject, value)


def _structured_name(claim: WorkerClaim) -> str:
    for entry in claim.output_contract:
        path = entry.get("path")
        if (
            isinstance(path, list)
            and len(path) in (5, 7)
            and isinstance(path[-1], str)
            and _object(entry.get("contract")).get("declared_type")
            == "StructuredOutput"
        ):
            return path[-1]
    raise AgentArtifactError()


def _contract(claim: WorkerClaim, name: str, kind: str) -> tuple[JsonObject, str]:
    path = ["graph", "nodes", claim.node_path, "outputs", name]
    for entry in claim.output_contract:
        actual = entry.get("path")
        if "@" in claim.node_path and isinstance(actual, list) and len(actual) == 7:
            if actual[:2] != ["graph", "subgraphs"] or actual[3:] != [
                "nodes",
                claim.node_path.rpartition(".")[2],
                "outputs",
                name,
            ]:
                continue
        elif actual != path:
            continue
        contract = _object(entry.get("contract"))
        text = render_object(contract, TextBudget(MAX_IMMUTABLE_BYTES))
        digest = sha256(text.encode("ascii")).hexdigest()
        if (
            entry.get("contract_digest") != digest
            or contract.get("declared_type") != kind
            or contract.get("execution_semantics")
            != claim.execution_context.execution_semantics
        ):
            raise AgentArtifactError()
        return contract, digest
    raise AgentArtifactError()


def _binding(contract: JsonObject) -> BuiltinArtifactTypeBinding:
    records = contract.get("type_contracts")
    if isinstance(records, list):
        for item in records:
            record = _object(item)
            name = record.get("name")
            if isinstance(name, str) and name == contract["declared_type"]:
                if (
                    record.get("builtin_revision") != "1"
                    or record.get("parent") is not None
                ):
                    raise AgentArtifactError()
                return BuiltinArtifactTypeBinding(
                    name,
                    _object(record.get("schema")),
                    None,
                    _object(record.get("descriptor")),
                )
    raise AgentArtifactError()


def _summary_bytes(
    contract: JsonObject, value: JsonObject, ctx: ProtocolContext, claim: WorkerClaim
) -> bytes:
    provider = StructuredOutputArtifactType({}, _binding(contract))
    inline = _object(contract.get("inline_schema"))
    schema = _object(inline.get("schema"))
    if claim.execution_context.kind == "agent" and not same_descriptor(
        claim.resolved_config.get("output_schema"), schema
    ):
        raise AgentArtifactError()
    records = cast(list[JsonObject], contract["type_contracts"])
    prepared = prepare_effective_artifact_type(
        StandardOutputInput(
            declared_type=provider.name,
            type_contracts=[
                {
                    key: field
                    for key, field in _object(record).items()
                    if key != "references"
                }
                for record in records
            ],
            inline_schema={"source": inline.get("source"), "schema": schema},
            execution_semantics=contract.get("execution_semantics"),
            checker_binding=contract.get("checker_binding"),
            schema_validation=contract.get("schema_validation"),
        ),
        effective_behavior_bindings(provider),
    )
    if not isinstance(prepared, EffectiveArtifactType):
        raise AgentArtifactError()
    decision = prepared.validate(value, ctx)
    if isinstance(decision, EffectiveInvalid):
        raise AgentArtifactError(
            schema_rule=decision.schema_rule, diagnosis=decision.diagnosis
        )
    if not isinstance(decision, EffectiveValid) or decision.digest_fields(ctx) != [""]:
        raise AgentArtifactError()
    return decision.value.canonical_bytes()


def _session_bytes(
    contract: JsonObject, value: JsonObject, ctx: ProtocolContext, claim: WorkerClaim
) -> bytes:
    provider = AgentSessionArtifactType({}, _binding(contract))
    if (
        contract.get("inline_schema") is not None
        or provider.validate(value, ctx)
        or provider.digest_fields(value, ctx) != [""]
    ):
        raise AgentArtifactError()
    metadata = _object(value.get("metadata"))
    if (
        _object(metadata.get("provenance")).get("worker_id")
        != claim.current_grant.worker_id
        or metadata.get("price_table_id") != claim.price_table_id
        or metadata.get("harness") != claim.resolved_config.get("harness")
        or not isinstance(harness := metadata.get("harness"), str)
        or harness not in VERSIONS
        or metadata.get("installed_version") != VERSIONS[harness]
        or claim.resolved_config.get("tools") is False
        and (
            metadata.get("turns") != 1
            or metadata.get("billing_class") != "subscription"
        )
        or value.get("transcript") != {"capture": "unavailable"}
    ):
        raise AgentArtifactError()
    return AgentSession(value).canonical_bytes()


class _Payload:
    def __init__(self, payload: bytes) -> None:
        self._source = BytesIO(payload)

    async def read(self, maximum: int) -> bytes:
        return self._source.read(maximum)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        chunk = await self.read(MAX_CHUNK_BYTES)
        if not chunk:
            raise StopAsyncIteration
        return chunk

    async def aclose(self) -> None:
        self._source.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object,
    ) -> None:
        await self.aclose()


class _Stage:
    def __init__(
        self, storage: LocalArtifactStorage, ctx: ProtocolContext, stage_id: str
    ) -> None:
        self.storage = storage
        self.ctx = ctx
        self.ref = StageRef(
            version=1, storage_identity=storage.identity(), stage_id=stage_id
        )
        self.issued: list[IssuedMutation] = []

    def operation(
        self, kind: StorageOperationKind, arguments: StorageModel
    ) -> StorageOperationRef:
        operation = StorageOperationRef.for_arguments(
            self.ref.storage_identity, self.ref.stage_id + "-" + kind, kind, arguments
        )
        self.issued.append(IssuedMutation(operation, arguments))
        return operation

    def returned(self, result: MutationResult) -> None:
        self.issued[-1] = replace(self.issued[-1], response=result)

    @contextmanager
    def attempt(
        self, kind: StorageOperationKind, arguments: StorageModel
    ) -> Generator[StorageOperationRef]:
        operation = self.operation(kind, arguments)
        with self.storage.track_registration(operation) as registration:
            try:
                yield operation
            except BaseException:
                if registration.unregistered:
                    self.issued.pop()
                raise

    async def release(self) -> None:
        stage = self.ref
        if len(self.issued) == 1 and self.issued[0].response is None:
            begin = await self.storage.observe(self.issued[0].operation, self.ctx)
            if begin.result != stage:
                return
            self.returned(stage)
        retire = self.operation("retire_stage", stage)
        retired, mutations = await self.storage.retire_with_receipts(
            retire, stage, self.ctx
        )
        if (
            not retired.completed
            or retired.remaining_bytes
            or retired.remaining_effects
        ):
            raise AgentArtifactError()
        self.returned(retired)
        observed = await self.storage.observe_publication(
            stage, tuple(self.issued), self.ctx, retirement=mutations
        )
        revision = observed.metadata_digest()
        request = StageReleaseRequest(
            version=1,
            stage=stage,
            persisted_outcome_revision=revision,
            issuance_closed=retire.operation_id,
            mutation_set_digest=revision,
        )
        result = await self.storage.release_stage(request, self.ctx)
        if result.state != "released":
            raise AgentArtifactError()

    async def publish(self, payload: bytes, digest: str) -> ContentRef:
        spec = StageSpec(
            version=1,
            stage=self.ref,
            payload_digest=digest,
            total_size=len(payload),
            content_type="application/json",
        )
        begin = self.operation("begin_stage", spec)
        try:
            stage = await complete(self.storage.begin_stage(begin, spec, self.ctx))
            self.returned(stage)
            part = PartSpec(
                version=1,
                index=0,
                byte_offset=0,
                size=len(payload),
                digest=digest,
                final=True,
            )
            with self.attempt(
                "write_part", StageWrite(version=1, stage=stage, spec=part)
            ) as write:
                written = await complete(
                    self.storage.write_part(
                        write, stage, part, _Payload(payload), self.ctx
                    )
                )
            self.returned(written)
            manifest = StageManifest(
                version=1,
                stage=stage,
                prefix=None,
                parts=(
                    ManifestPart(
                        version=1, spec=part, part_identity=written.part_identity
                    ),
                ),
            )
            with self.attempt("seal_stage", manifest) as seal:
                sealed = await complete(
                    self.storage.seal_stage(seal, stage, manifest, self.ctx)
                )
            self.returned(sealed)
            if (
                not sealed.source_complete
                or sealed.total_size != len(payload)
                or sealed.payload_digest != digest
            ):
                raise AgentArtifactError()
            address = ContentAddress(
                version=1,
                storage_identity=stage.storage_identity,
                payload_digest=digest,
            )
            arguments = PromotionArguments(
                version=1, content=sealed, address=address, content_generation=1
            )
            with self.attempt("promote", arguments) as promote:
                request = PromotionRequest(
                    version=1, arguments=arguments, operation=promote
                )
                result = await complete(self.storage.promote(request, self.ctx))
            self.returned(result)
            if result.content.address != address or result.content.total_size != len(
                payload
            ):
                raise AgentArtifactError()
            return result.content
        finally:
            await complete(self.release())


class AgentArtifacts:
    def __init__(self, root: Path) -> None:
        self._config = LocalStorageConfiguration(
            root=str(root), limits=StorageLimits(version=1)
        )
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _open(self) -> AsyncGenerator[LocalArtifactStorage]:
        storage = await finish_releasing(
            asyncio.to_thread(LocalArtifactStorage, self._config),
            LocalArtifactStorage.aclose,
        )
        try:
            yield storage
        finally:
            await complete(storage.aclose())

    async def _publish(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        name: str,
        contract: str,
        payload: bytes,
    ) -> ContentRef:
        if (
            ctx.namespace_id != claim.namespace_id
            or ctx.run_id != claim.run_id
            or ctx.attempt_id != claim.attempt_id
            or claim.execution_context.kind not in ("agent", "command")
        ):
            raise AgentArtifactError()
        digest = "sha256:" + sha256(payload).hexdigest()
        binding: JsonObject = {
            "namespace_id": claim.namespace_id,
            "run_id": claim.run_id,
            "attempt_id": claim.attempt_id,
            "worker_id": claim.current_grant.worker_id,
            "destination": name,
            "contract_digest": contract,
            "payload_digest": digest,
            "nonce": random_identity(),
        }
        stage_id = sha256(canonical_bytes(binding)).hexdigest()
        async with self._open() as storage:
            return await _Stage(storage, ctx, stage_id).publish(payload, digest)

    async def save_trace(
        self, ctx: ProtocolContext, claim: WorkerClaim, payload: bytes
    ) -> ContentRef:
        async with self._lock:
            return await self._publish(
                ctx,
                claim,
                "attempt_trace",
                claim.execution_context.execution_contract_digest,
                payload,
            )

    async def trace_range(
        self, ctx: ProtocolContext, content: ContentRef, offset: int, length: int
    ) -> bytes:
        data = bytearray()
        async with self._lock, self._open() as storage:
            if storage.identity() != content.address.storage_identity:
                raise AgentArtifactError()
            while len(data) < length:
                count = min(MAX_CHUNK_BYTES, length - len(data))
                start = len(data)
                async with await storage.get_range(
                    content, offset + start, count, ctx
                ) as stream:
                    async for chunk in stream:
                        if len(data) + len(chunk) > start + count:
                            raise AgentArtifactError()
                        data.extend(chunk)
                if len(data) != start + count:
                    raise AgentArtifactError()
        return bytes(data)

    async def save_request(
        self, ctx: ProtocolContext, claim: WorkerClaim, request: bytes
    ) -> ClaimRequestDescriptor:
        if type(request) is not bytes or not 0 < len(request) <= MAX_JSON_BYTES:
            raise AgentArtifactError()
        async with self._lock:
            content = await self._publish(
                ctx,
                claim,
                "request",
                claim.execution_context.execution_contract_digest,
                request,
            )
        return ClaimRequestDescriptor(
            version=1,
            digest=content.address.payload_digest,
            storage_ref=content,
            payload_state="present",
            retention_class="combined",
        )

    async def save(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        summary: JsonObject,
        session: JsonObject,
        *,
        model: str,
        source_binding_digest: str,
    ) -> tuple[AgentArtifact, AgentArtifact]:
        if (
            claim.execution_context.kind != "agent"
            or len(claim.output_contract) != 2 + int(claim.publishes_change)
            or type(summary) is not dict
            or ctx.request_digest is None
        ):
            raise AgentArtifactError()
        try:
            port = _structured_name(claim)
            structured, summary_contract = _contract(claim, port, "StructuredOutput")
            native, session_contract = _contract(claim, "session", "AgentSession")
            summary_bytes = _summary_bytes(structured, summary, ctx, claim)
            session_bytes = _session_bytes(native, session, ctx, claim)
            if (
                claim.resolved_config.get("tools") is False
                and claim.resolved_config.get("harness") == "pi"
                and claim.resolved_config.get("model") != model
            ):
                raise AgentArtifactError()
            if source_binding_digest != source_digest(
                claim.attempt_id,
                claim.node_path,
                ctx.request_digest,
                model,
                sha256(summary_bytes).hexdigest(),
                sha256(session_bytes).hexdigest(),
                harness=str(claim.resolved_config["harness"]),
                tools_disabled=claim.resolved_config.get("tools") is False,
            ):
                raise AgentArtifactError()
        except (
            GraphValueRejected,
            KoraProtocolError,
            AgentSessionValidationError,
            PersonalResultError,
        ):
            raise AgentArtifactError() from None

        return await self._save_pair(
            ctx,
            claim,
            {"model": model},
            (port, "StructuredOutput", summary_contract, summary_bytes),
            ("session", "AgentSession", session_contract, session_bytes),
        )

    async def save_change(
        self, ctx: ProtocolContext, claim: WorkerClaim, patch: WorkerPatch
    ) -> AgentArtifact:
        repo = repository_request(claim.resolved_config)
        if not claim.publishes_change or repo is None or patch.change is None:
            raise AgentArtifactError()
        try:
            change = parse_vcs_ref(dict(patch.change))
            payload = canonical_vcs_ref(change)
        except VcsRefValidationError:
            raise AgentArtifactError() from None
        if (
            change.branch != "kora/change/" + claim.attempt_id
            or change.repo != repo.repo
            or change.base_commit != patch.base_rev
            or not commit_id(change.commit)
            or len(change.commit) != len(change.base_commit)
            or change.pushed_by.kind != "local_service"
            or (patch.size_bytes == 0) != (change.commit == change.base_commit)
            or (patch.size_bytes == 0) != (not change.changed_paths)
            or (patch.size_bytes == 0) != (not change.diff_stat)
        ):
            raise AgentArtifactError()
        _, contract = _contract(claim, "change", "VcsRef")
        async with self._lock:
            content = await self._publish(ctx, claim, "change", contract, payload)
        digest = sha256(payload).hexdigest()
        return AgentArtifact(
            run_id=claim.run_id,
            attempt_id=claim.attempt_id,
            output_name="change",
            type_name="VcsRef",
            contract_digest=contract,
            digest=digest,
            payload_digest=digest,
            size=len(payload),
            storage_ref=content.canonical_bytes().decode("ascii"),
            validation_result={"patch_sha256": patch.sha256},
            digest_selection={"fields": [""]},
            payload=payload,
        )

    async def save_report(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        report: JsonObject,
        receipt: JsonObject,
        revision: str,
    ) -> tuple[AgentArtifact, AgentArtifact]:
        if (
            claim.execution_context.kind != "command"
            or len(claim.output_contract) != 2
            or ctx.request_digest is None
        ):
            raise AgentArtifactError()
        port = _structured_name(claim)
        structured, report_contract = _contract(claim, port, "StructuredOutput")
        native, result_contract = _contract(claim, "result", "CommandResult")
        output = StructuredOutputArtifactType({}, _binding(structured))
        command = CommandResultArtifactType({}, _binding(native))
        if (
            native.get("inline_schema") is not None
            or output.validate(report, ctx)
            or output.digest_fields(report, ctx) != [""]
            or command.validate(receipt, ctx)
            or command.digest_fields(receipt, ctx) != [""]
        ):
            raise AgentArtifactError()
        return await self._save_pair(
            ctx,
            claim,
            {"script_revision": revision},
            (
                port,
                "StructuredOutput",
                report_contract,
                _summary_bytes(structured, report, ctx, claim)
                if structured.get("inline_schema") is not None
                else parse_structured_output(report).canonical_bytes(),
            ),
            (
                "result",
                "CommandResult",
                result_contract,
                CommandResult(receipt).canonical_bytes(),
            ),
        )

    async def _save_pair(
        self,
        ctx: ProtocolContext,
        claim: WorkerClaim,
        metadata: JsonObject,
        first: tuple[str, str, str, bytes],
        second: tuple[str, str, str, bytes],
    ) -> tuple[AgentArtifact, AgentArtifact]:
        execution = claim.execution_context
        producer: JsonObject = {
            "execution_contract_digest": execution.execution_contract_digest,
            "worker_id": claim.current_grant.worker_id,
            **metadata,
        }

        async def store(
            name: str, kind: str, contract: str, payload: bytes
        ) -> AgentArtifact:
            content = await self._publish(ctx, claim, name, contract, payload)
            digest = content.address.payload_digest.removeprefix("sha256:")
            return AgentArtifact(
                run_id=claim.run_id,
                attempt_id=claim.attempt_id,
                output_name=name,
                type_name=kind,
                contract_digest=contract,
                digest=digest,
                payload_digest=digest,
                size=len(payload),
                storage_ref=content.canonical_bytes().decode("ascii"),
                validation_result={"outcome": "valid", **producer},
                digest_selection={"fields": [""]},
                payload=payload,
            )

        async with self._lock:
            return await store(*first), await store(*second)

    async def read(
        self,
        ctx: ProtocolContext,
        *,
        storage_ref: str,
        size: int,
        payload_digest: str,
        type_name: str,
    ) -> JsonObject:
        if (
            type(storage_ref) is not str
            or type(payload_digest) is not str
            or len(payload_digest) != 64
            or type(type_name) is not str
        ):
            raise AgentArtifactError()
        limit = {
            "StructuredOutput": MAX_JSON_BYTES,
            "VcsRef": MAX_JSON_BYTES,
            "AgentSession": MAX_LOGICAL_BYTES,
            "CommandResult": 8192,
        }.get(type_name)
        if limit is None or type(size) is not int or not 0 < size <= limit:
            raise AgentArtifactError()
        try:
            content = ContentRef.model_validate_json(storage_ref)
        except ValueError:
            raise AgentArtifactError() from None
        if (
            content.total_size != size
            or content.address.payload_digest != "sha256:" + payload_digest
            or content.canonical_bytes().decode("ascii") != storage_ref
        ):
            raise AgentArtifactError()
        payload = await self._content(ctx, content, size, payload_digest)
        try:
            if type_name == "VcsRef":
                ref = parse_vcs_ref_json(payload)
                if canonical_vcs_ref(ref) != payload:
                    raise AgentArtifactError()
                return checked_projection(ref)
            if type_name == "AgentSession":
                return checked_agent_session(payload)
            if type_name == "CommandResult":
                return checked_command_result(payload)
            return _object(checked_structured_output(payload))
        except (
            AgentSessionValidationError,
            VcsRefValidationError,
            StructuredOutputValidationError,
            CommandResultValidationError,
        ):
            raise AgentArtifactError() from None

    async def read_request(
        self, ctx: ProtocolContext, descriptor: ClaimRequestDescriptor
    ) -> JsonObject:
        size = descriptor.storage_ref.total_size
        if (
            not 0 < size <= MAX_JSON_BYTES
            or descriptor.digest != descriptor.storage_ref.address.payload_digest
        ):
            raise AgentArtifactError()
        raw = await self._content(
            ctx, descriptor.storage_ref, size, descriptor.digest.removeprefix("sha256:")
        )
        try:
            document = ObjectReader(raw.decode("utf-8")).object()
            if canonical_bytes(document) != raw:
                raise AgentArtifactError()
            return document
        except (UnicodeError, GraphValueRejected, RecursionError):
            raise AgentArtifactError() from None

    async def _content(
        self, ctx: ProtocolContext, content: ContentRef, size: int, payload_digest: str
    ) -> bytes:
        data = bytearray()
        async with self._lock, self._open() as storage:
            if storage.identity() != content.address.storage_identity:
                raise AgentArtifactError()
            async with await storage.get(content, ctx) as stream:
                async for chunk in stream:
                    if len(data) + len(chunk) > size:
                        raise AgentArtifactError()
                    data.extend(chunk)
        if len(data) != size or sha256(data).hexdigest() != payload_digest:
            raise AgentArtifactError()
        return bytes(data)
