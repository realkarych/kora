from contextlib import ExitStack
from dataclasses import dataclass
from typing import Final

from kora.plugins.storage.errors import refuse
from kora.plugins.storage.payload import PrivateFile
from kora.plugins.storage.state import (
    LocalState,
    integer,
    receipt_bytes,
    stage_receipts,
)
from kora.protocols.storage_models import (
    MAX_STORAGE_METADATA,
    ContentRef,
    MutationObservation,
    MutationReceipt,
    MutationResult,
    NoEffectFailure,
    PartRef,
    PromotionArguments,
    PromotionResult,
    SealedStage,
    StageManifest,
    StageRef,
    StageRetirement,
    StageSpec,
    StageWrite,
    StorageModel,
    StorageMutationSet,
    StorageOperationRef,
)

PUBLICATION: Final = ("begin_stage", "write_part", "seal_stage", "promote")
SEMANTICS: Final = {
    "begin_stage": "begin",
    "write_part": "part-0",
    "seal_stage": "seal",
    "promote": "promote",
    "retire_stage": "retire",
}


@dataclass(frozen=True)
class IssuedMutation:
    operation: StorageOperationRef
    arguments: StorageModel
    response: MutationResult | None = None

    def belongs_to(self, stage: StageRef) -> bool:
        op = self.operation
        if op.storage_identity != stage.storage_identity or not op.matches(
            op.kind, self.arguments
        ):
            return False
        match op.kind, self.arguments:
            case "begin_stage", StageSpec() as spec:
                return spec.stage == stage
            case "write_part", StageWrite() as write:
                return (
                    write.stage == stage and write.spec.index == 0 and write.spec.final
                )
            case "seal_stage", StageManifest() as manifest:
                return (
                    manifest.stage == stage
                    and len(manifest.parts) == 1
                    and manifest.prefix is None
                )
            case "promote", PromotionArguments() as promotion:
                return (
                    isinstance(promotion.content, SealedStage)
                    and promotion.content.stage == stage
                    and promotion.address.storage_identity == stage.storage_identity
                    and promotion.address.payload_digest
                    == promotion.content.payload_digest
                )
            case "retire_stage", StageRef() as retired:
                return retired == stage
            case _:
                return False


def verify_result(
    issued: IssuedMutation,
    result: MutationResult,
    spec: StageSpec,
    identity: PrivateFile | None,
    candidate: ContentRef | None,
    ready: int,
) -> None:
    operation = issued.operation
    if isinstance(result, NoEffectFailure):
        if (
            issued.response is not None
            or operation.kind not in {"write_part", "seal_stage", "promote"}
            or result.operation != operation
            or result.code != "storage_issuer_closed"
        ):
            refuse("storage_integrity")
        return
    match issued.arguments, result:
        case StageSpec() as begin, StageRef() as stage:
            valid = begin == spec and stage == spec.stage
        case StageWrite() as write, PartRef() as part:
            valid = (
                part.stage == spec.stage
                and part.spec == write.spec
                and identity is not None
                and identity.inode is not None
                and part.part_identity == identity.private_identity
            )
        case StageManifest() as manifest, SealedStage() as sealed:
            valid = (
                sealed.stage == spec.stage
                and sealed.seal_identity == operation.operation_id
                and sealed.manifest_digest == manifest.metadata_digest()
                and sealed.source_complete
                and sealed.total_size == spec.total_size
                and sealed.payload_digest == spec.payload_digest
            )
        case PromotionArguments() as promotion, PromotionResult() as promoted:
            valid = (
                promoted.operation == operation
                and promoted.content.address == promotion.address
                and promoted.content.total_size == spec.total_size
                and promoted.created_object == (promoted.content == candidate)
                and (not promoted.created_object or ready == 1)
            )
        case StageRef(), StageRetirement() as retired:
            valid = (
                retired.stage == spec.stage
                and retired.operation == operation
                and retired.closed_to_mutations
                and retired.completed
                and not retired.remaining_bytes
                and not retired.remaining_effects
            )
        case _:
            refuse("storage_integrity")
    if not valid:
        refuse("storage_integrity")


def publication_receipt(
    row: tuple[object, ...], issued: IssuedMutation, spec: StageSpec, device: int
) -> MutationReceipt:
    key, semantic, operation, args, result, details, publication, address, ready = row
    op = issued.operation
    if (
        key != op.operation_id.encode()
        or semantic != SEMANTICS[op.kind].encode()
        or StorageOperationRef.model_validate_json(receipt_bytes(operation)) != op
        or type(issued.arguments).model_validate_json(receipt_bytes(args))
        != issued.arguments
    ):
        refuse("storage_integrity")
    saved = MutationObservation.model_validate_json(receipt_bytes(result))
    if saved.operation != op or saved.state != "settled" or saved.result is None:
        refuse("storage_integrity")
    identity = None
    if op.kind in {"write_part", "promote"}:
        identity = PrivateFile.model_validate_json(receipt_bytes(details))
        if identity.device != device:
            refuse("storage_integrity")
    elif details is not None:
        refuse("storage_integrity")
    candidate = None
    flag = integer(ready)
    if op.kind == "promote":
        candidate = ContentRef.model_validate_json(receipt_bytes(publication))
        if (
            candidate.address.storage_identity != spec.stage.storage_identity
            or candidate.address.payload_digest != spec.payload_digest
            or candidate.total_size != spec.total_size
            or address != spec.payload_digest.encode()
            or flag > 1
            or (flag == 1 and (identity is None or identity.inode is None))
        ):
            refuse("storage_integrity")
    elif publication is not None or address is not None or flag:
        refuse("storage_integrity")
    verify_result(issued, saved.result, spec, identity, candidate, flag)
    outcome_digest = saved.result.metadata_digest()
    if (
        issued.response is not None
        and issued.response.metadata_digest() != outcome_digest
    ):
        refuse("storage_integrity")
    return MutationReceipt(
        version=1,
        operation_id=op.operation_id,
        kind=op.kind,
        request_digest=op.request_digest,
        outcome_digest=outcome_digest,
    )


def publication_receipts(
    state: LocalState,
    stage: StageRef,
    issued: tuple[IssuedMutation, ...],
    retirement: StorageMutationSet | None = None,
) -> StorageMutationSet:
    if not 2 <= len(issued) <= len(PUBLICATION) + 1:
        refuse("storage_conflict")
    if (
        stage.storage_identity != state.root.identity
        or (retirement is not None and retirement.stage != stage)
        or tuple(item.operation.kind for item in issued)
        != (*PUBLICATION[: len(issued) - 1], "retire_stage")
        or len({item.operation.operation_id for item in issued}) != len(issued)
        or any(not item.belongs_to(stage) for item in issued)
        or any(item.response is None for item in issued[:-2])
        or issued[0].response != stage
        or issued[-1].response is None
    ):
        refuse("storage_conflict")
    ordered = sorted(issued, key=lambda item: item.operation.operation_id)
    with ExitStack() as ownership, state.transaction() as connection:
        connection.set_length_limit(MAX_STORAGE_METADATA)
        record = state.stage(connection, stage)
        if record is None or record[1] != "retired" or record[2]:
            refuse("storage_conflict")
        slot, _, _, spec = record
        if (
            slot >= state.root.manifest.limits.stage_slots
            or spec is None
            or spec.stage != stage
        ):
            refuse("storage_integrity")
        lease = state.root.try_lock(f"stage-{slot}")
        if lease is None:
            refuse("storage_busy")
        ownership.enter_context(lease)
        saved = stage_receipts(
            connection,
            stage,
            "operation_id",
            "semantic",
            "operation",
            "arguments",
            "result",
            "details",
            "publication",
            "address_digest",
            "publication_ready",
            limit=len(issued),
        )
        receipts = tuple(
            publication_receipt(row, item, spec, state.root.manifest.device)
            for row, item in zip(saved, ordered, strict=True)
        )
        observed = StorageMutationSet(version=1, stage=stage, receipts=receipts)
        if retirement is not None and observed != retirement:
            refuse("storage_integrity")
        return observed
