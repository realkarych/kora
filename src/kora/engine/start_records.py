import hashlib
import json
import math
from dataclasses import dataclass
from typing import Annotated, Literal, Never, Self, TypeAlias, cast

from pydantic import (
    MISSING,
    AfterValidator,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    model_validator,
)

from kora.db.identifiers import is_identifier
from kora.ir.graph_json import plain_ascii_text, quoted_character_width
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.errors import raise_safe
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Sha256

MAX_PARAMS_BYTES: int = 4_194_304
MAX_PARAMS_DEPTH: int = 32
MAX_IDENTITY_BYTES: int = MAX_PARAMS_BYTES + 1024
MAX_RECEIPT_BYTES: int = 4096
MIN_INTEGER: int = -(2**63)
MAX_INTEGER: int = 2**63 - 1
PARAMETERS_MEMBER = b',"params":'
_PREPARED_MANUAL_START = object()


class StartRecordRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("the manual start record is invalid")


def refuse() -> Never:
    raise StartRecordRejected()


def identifier(value: str) -> str:
    if not is_identifier(value):
        refuse()
    return value


StoredIdentifier: TypeAlias = Annotated[StrictStr, AfterValidator(identifier)]


class StartRecord(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


class StartScope(StartRecord):
    namespace_id: StoredIdentifier
    graph_id: StoredIdentifier


class ManualStartIdentity(StartScope):
    request_digest: Sha256


class PreparedManualStartRequest:
    __slots__ = (
        "_identity",
        "_parameter_bytes",
        "_graph_version_id",
        "_allow_unenforced_secrets",
        "rotation_target_id",
    )
    _identity: ManualStartIdentity
    _parameter_bytes: bytes
    _graph_version_id: str | None
    _allow_unenforced_secrets: bool
    rotation_target_id: str | None

    def __new__(
        cls,
        issuer: object,
        identity: ManualStartIdentity,
        parameter_bytes: bytes,
        graph_version_id: str | None,
        allow_unenforced_secrets: bool,
        rotation_target_id: str | None = None,
    ) -> Self:
        if issuer is not _PREPARED_MANUAL_START:
            del (
                issuer,
                identity,
                parameter_bytes,
                graph_version_id,
                allow_unenforced_secrets,
                rotation_target_id,
            )
            raise TypeError("manual start request requires checked preparation")
        request = super().__new__(cls)
        object.__setattr__(request, "_identity", identity)
        object.__setattr__(request, "_parameter_bytes", parameter_bytes)
        object.__setattr__(request, "_graph_version_id", graph_version_id)
        object.__setattr__(
            request, "_allow_unenforced_secrets", allow_unenforced_secrets
        )
        object.__setattr__(request, "rotation_target_id", rotation_target_id)
        return request

    @property
    def identity(self) -> ManualStartIdentity:
        return self._identity.model_copy()

    @property
    def graph_version_id(self) -> str | None:
        return self._graph_version_id

    @property
    def allow_unenforced_secrets(self) -> bool:
        return self._allow_unenforced_secrets

    def parameter_bytes(self) -> bytes:
        return self._parameter_bytes

    def parameters(self) -> JsonObject:
        decoded: object = json.loads(self._parameter_bytes)
        if type(decoded) is not dict:
            refuse()
        return cast(JsonObject, decoded)

    def __setattr__(self, name: str, value: object) -> Never:
        raise AttributeError("prepared manual start request is immutable")

    def __delattr__(self, name: str) -> Never:
        raise AttributeError("prepared manual start request is immutable")

    def __getstate__(self) -> Never:
        raise TypeError("prepared manual start request requires explicit access")


class AcceptedStart(StartRecord):
    outcome: Literal["accepted"]
    run_id: StoredIdentifier
    graph_version_id: StoredIdentifier
    status: Literal["pending"]


class SkippedStart(StartRecord):
    outcome: Literal["skipped"]
    reason: Literal["overlap"]
    run_id: None


StartOutcome: TypeAlias = AcceptedStart | SkippedStart


class StartOrigin(StartRecord):
    kind: Literal["manual", "cron", "webhook"]
    binding_id: StoredIdentifier | MISSING = MISSING

    @model_validator(mode="after")
    def check_binding(self) -> Self:
        if (self.kind == "webhook") != (self.binding_id is not MISSING):
            refuse()
        return self


class StartReceipt(ManualStartIdentity, StartOrigin):
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    response: Annotated[StartOutcome, Field(discriminator="outcome")]


@dataclass
class JsonBudget:
    remaining: int
    max_depth: int

    def spend(self, size: int) -> None:
        if size > self.remaining:
            refuse()
        self.remaining -= size

    def string(self, value: str) -> None:
        self.spend(len(value) + 2)
        if plain_ascii_text(value):
            return
        for char in value:
            if 0xD800 <= ord(char) <= 0xDFFF:
                refuse()
            self.spend(quoted_character_width(char, ascii_only=False) - 1)

    def visit(self, value: object, depth: int) -> None:
        if type(value) is str:
            self.string(value)
        elif value is None or type(value) is bool:
            self.spend(5 if value is False else 4)
        elif type(value) is int:
            if not MIN_INTEGER <= value <= MAX_INTEGER:
                refuse()
            self.spend(len(str(value)))
        elif type(value) is float:
            if not math.isfinite(value):
                refuse()
            self.spend(len(repr(value)))
        elif type(value) is dict:
            if depth > self.max_depth:
                refuse()
            mapping = cast(dict[object, object], value)
            self.spend(2 + max(0, len(mapping) - 1) + len(mapping))
            for key, child in mapping.items():
                if type(key) is not str:
                    refuse()
                self.string(key)
                self.visit(child, depth + 1)
        elif type(value) is list:
            if depth > self.max_depth:
                refuse()
            sequence = cast(list[object], value)
            self.spend(2 + max(0, len(sequence) - 1))
            for child in sequence:
                self.visit(child, depth + 1)
        else:
            refuse()


def bounded_object(value: object, max_bytes: int, max_depth: int) -> JsonObject:
    if type(value) is not dict:
        refuse()
    JsonBudget(max_bytes, max_depth).visit(cast(dict[object, object], value), 0)
    return cast(JsonObject, value)


def _prepare_manual_start_request(
    namespace_id: str,
    graph_id: str,
    params: object,
    graph_version_id: str | None,
    allow_unenforced_secrets: bool,
    rotation_target_id: str | None,
) -> PreparedManualStartRequest:
    scope = StartScope(namespace_id=namespace_id, graph_id=graph_id)
    if type(allow_unenforced_secrets) is not bool:
        refuse()
    selector: JsonObject = {"kind": "latest"}
    if graph_version_id is not None:
        if type(graph_version_id) is not str:
            refuse()
        selector = {"kind": "version", "id": identifier(graph_version_id)}
    admitted = bounded_object(params, MAX_PARAMS_BYTES, MAX_PARAMS_DEPTH)
    parameter_bytes = canonical_bytes(admitted)
    fixed_envelope: JsonObject = {
        "format": "manual-start/1",
        "namespace_id": scope.namespace_id,
        "graph_id": scope.graph_id,
        "graph_version": selector,
        "allow_unenforced_secrets": allow_unenforced_secrets,
    }
    if rotation_target_id is not None:
        if not 1 <= len(rotation_target_id) <= 64:
            refuse()
        fixed_envelope["rotation_target_id"] = rotation_target_id
    prefix = canonical_bytes(fixed_envelope)[:-1] + PARAMETERS_MEMBER
    if (
        len(parameter_bytes) > MAX_PARAMS_BYTES
        or len(prefix) + len(parameter_bytes) + 1 > MAX_IDENTITY_BYTES
    ):
        refuse()
    digest = hashlib.sha256(prefix)
    digest.update(parameter_bytes)
    digest.update(b"}")
    identity = ManualStartIdentity(
        namespace_id=scope.namespace_id,
        graph_id=scope.graph_id,
        request_digest=digest.hexdigest(),
    )
    return PreparedManualStartRequest(
        _PREPARED_MANUAL_START,
        identity,
        parameter_bytes,
        graph_version_id,
        allow_unenforced_secrets,
        rotation_target_id,
    )


def prepare_manual_start_request(
    namespace_id: str,
    graph_id: str,
    params: object,
    *,
    graph_version_id: str | None = None,
    allow_unenforced_secrets: bool = False,
    rotation_target_id: str | None = None,
) -> PreparedManualStartRequest:
    try:
        return _prepare_manual_start_request(
            namespace_id,
            graph_id,
            params,
            graph_version_id,
            allow_unenforced_secrets,
            rotation_target_id,
        )
    except (ValueError, TypeError, RecursionError, OverflowError):
        del namespace_id, graph_id, params, graph_version_id, allow_unenforced_secrets
        del rotation_target_id
    raise_safe(StartRecordRejected())


def prepare_manual_start(
    namespace_id: str,
    graph_id: str,
    params: object,
    *,
    graph_version_id: str | None = None,
    allow_unenforced_secrets: bool = False,
) -> ManualStartIdentity:
    try:
        return prepare_manual_start_request(
            namespace_id,
            graph_id,
            params,
            graph_version_id=graph_version_id,
            allow_unenforced_secrets=allow_unenforced_secrets,
        ).identity
    except StartRecordRejected:
        del namespace_id, graph_id, params, graph_version_id, allow_unenforced_secrets
        raise


def decode_start_receipt(value: object) -> StartReceipt:
    try:
        return StartReceipt.model_validate(bounded_object(value, MAX_RECEIPT_BYTES, 2))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise StartRecordRejected() from None


def start_receipt_document(receipt: StartReceipt) -> dict[str, JsonValue]:
    try:
        document = bounded_object(receipt.model_dump(mode="json"), MAX_RECEIPT_BYTES, 2)
        decode_start_receipt(document)
        return document
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise StartRecordRejected() from None
