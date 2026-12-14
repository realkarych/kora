from collections.abc import Collection, Iterator
from dataclasses import dataclass
from functools import cmp_to_key
from hashlib import sha256
from typing import Never, Self, cast
from unicodedata import is_normalized

from pydantic import MISSING, TypeAdapter, ValidationError

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.engine.graph_types import read_document
from kora.ir.config import COMMAND_RESOURCE_MAX_BYTES, CommandConfig
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonValue
from kora.ir.structured_json import encode_snapshot
from kora.ir.topology import CommandNode
from kora.observability.errors import raise_safe
from kora.protocols.identity_records import Identifier
from kora.protocols.storage_models import StorageIdentity

INTERPRETATION = "kora.command-resources.v1"
EMPTY_DIGEST = "sha256:4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
MAX_FILES = 64
MAX_CONTENT_BYTES = 1_048_576
MAX_GRAPH_SELECTOR_CHARS = 64
SHA256_FIXED_WORK = 256
STORE_IDENTIFIER: TypeAdapter[str] = TypeAdapter(Identifier)
_ABSENT = object()


@dataclass(frozen=True, slots=True)
class CommandManifestLimits:
    ir_bytes: int
    scratch: int
    work: int


@dataclass(frozen=True, slots=True, repr=False)
class GraphDeploymentSelectors:
    authorized_namespace_name: str
    route_graph: str
    request_graph: str


class DeclaredCommandManifests:
    __slots__ = ("_text",)
    _text: str

    def __init__(self, text: str) -> None:
        object.__setattr__(self, "_text", text)

    def __setattr__(self, name: str, value: object) -> Never:
        raise AttributeError("command resource manifests are immutable")

    def __delattr__(self, name: str) -> Never:
        raise AttributeError("command resource manifests are immutable")

    @property
    def text(self) -> str:
        return self._text

    def __getstate__(self) -> Never:
        raise TypeError("command resource manifests require explicit access")


class CommandResourceContent:
    __slots__ = ("path", "name", "data")
    path: tuple[str, ...]
    name: str
    data: bytes

    def __new__(cls, path: tuple[str, ...], name: str, data: bytes) -> Self:
        content = super().__new__(cls)
        object.__setattr__(content, "path", path)
        object.__setattr__(content, "name", name)
        object.__setattr__(content, "data", data)
        return content

    def __setattr__(self, name: str, value: object) -> Never:
        raise AttributeError("command resource contents are immutable")

    def __delattr__(self, name: str) -> Never:
        raise AttributeError("command resource contents are immutable")

    def __getstate__(self) -> Never:
        raise TypeError("command resource contents require explicit access")


class PreparedCommandStageGroup:
    __slots__ = ("store_id", "payload_digest", "data", "ordinals")
    store_id: str
    payload_digest: str
    data: bytes
    ordinals: tuple[int, ...]

    def __new__(
        cls,
        store_id: str,
        payload_digest: str,
        data: bytes,
        ordinals: tuple[int, ...],
    ) -> Self:
        group = super().__new__(cls)
        object.__setattr__(group, "store_id", store_id)
        object.__setattr__(group, "payload_digest", payload_digest)
        object.__setattr__(group, "data", data)
        object.__setattr__(group, "ordinals", ordinals)
        return group

    @property
    def total_size(self) -> int:
        return len(self.data)

    def __setattr__(self, name: str, value: object) -> Never:
        raise AttributeError("command stage groups are immutable")

    def __delattr__(self, name: str) -> Never:
        raise AttributeError("command stage groups are immutable")

    def __getstate__(self) -> Never:
        raise TypeError("command stage groups require explicit access")


@dataclass(slots=True, repr=False)
class _StageGroupParts:
    key: bytes
    data: bytes
    ordinals: list[int]


class ManifestAdmission:
    def __init__(self, limits: CommandManifestLimits) -> None:
        self.source: TextBudget = TextBudget(limits.ir_bytes)
        self.scratch: TextBudget = TextBudget(limits.scratch)
        self.work: TextBudget = TextBudget(limits.work)
        self.files: int = 0
        self.content: int = 0

    def keep(self, units: int) -> None:
        self.scratch.reserve(units)
        self.work.reserve(units)

    def add_file(self, size: int) -> None:
        self.files += 1
        self.content += size
        if self.files > MAX_FILES or self.content > MAX_CONTENT_BYTES:
            raise GraphValueRejected(GraphValueFailure.INVALID)

    def compare_keys(self, left: bytes, right: bytes) -> int:
        self.work.reserve(2 * min(len(left), len(right)) + 1)
        return int(left > right) - int(left < right)

    def admit_sort(self, count: int) -> None:
        self.keep(3 * count)
        self.work.reserve(count * (64 + 4 * count.bit_length()))

    def ordered(self, values: Collection[bytes]) -> list[bytes]:
        self.admit_sort(len(values))
        return sorted(values, key=cmp_to_key(self.compare_keys))


class ManifestTextBudget(TextBudget):
    def __init__(self, admission: ManifestAdmission) -> None:
        super().__init__(
            min(admission.scratch.remaining, admission.work.remaining) // 3
        )
        self.admission: ManifestAdmission = admission

    def reserve(self, count: int) -> None:
        super().reserve(count)
        self.admission.keep(3 * count)


def _admit_source(text: str, admission: ManifestAdmission) -> None:
    if type(text) is not str or not text.isascii():
        raise GraphValueRejected(GraphValueFailure.INVALID)
    if len(text) > admission.source.remaining:
        raise GraphValueRejected(GraphValueFailure.BUDGET)
    admission.keep(3 * len(text))
    admission.work.reserve(len(text))
    quoted = False
    escaped = False
    width = 0
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char in "0123456789.eE-+":
            width += 1
        else:
            if width:
                admission.work.reserve(2 * width * width)
                width = 0
            quoted = char == '"'
    admission.work.reserve(2 * width * width)


def _commands(
    document: GraphDocument, admission: ManifestAdmission
) -> Iterator[tuple[list[JsonValue], CommandConfig]]:
    for name, node in document.graph.nodes.items():
        admission.work.reserve(1)
        if isinstance(node, CommandNode):
            admission.keep(3)
            yield ["graph", "nodes", name], node.config
    bodies = document.graph.subgraphs
    if bodies is MISSING:
        return
    for body, definition in bodies.items():
        admission.work.reserve(1)
        for name, node in definition.nodes.items():
            admission.work.reserve(1)
            if isinstance(node, CommandNode):
                admission.keep(5)
                yield ["graph", "subgraphs", body, "nodes", name], node.config


def _resource_manifest(
    config: CommandConfig, admission: ManifestAdmission
) -> tuple[str | None, list[JsonValue]]:
    resources = config.resources
    digest = config.resource_set_digest
    if resources is MISSING or not resources:
        if digest is not MISSING and (resources is MISSING or digest != EMPTY_DIGEST):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        admission.keep(1)
        return None, []
    if digest is MISSING:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    admission.keep(1)
    by_name: dict[bytes, JsonObject] = {}
    jcs_bytes = 2
    for resource in resources:
        admission.add_file(resource.size)
        name = resource.name
        length = len(name)
        admission.keep(20 * length + 6)
        if not name.isascii():
            admission.work.reserve(length * length)
        try:
            key = name.encode("utf-8")
        except UnicodeEncodeError:
            raise GraphValueRejected(GraphValueFailure.INVALID) from None
        if not is_normalized("NFC", name) or key in by_name:
            raise GraphValueRejected(GraphValueFailure.INVALID)
        by_name[key] = {
            "name": name,
            "sha256": resource.sha256,
            "size": resource.size,
            "executable": resource.executable,
        }
        jcs_bytes += 160 + 2 * len(key)
    ordered = admission.ordered(by_name.keys())
    admission.keep(2 * jcs_bytes + len(ordered))
    admission.work.reserve(jcs_bytes)
    files: list[JsonValue] = [by_name[key] for key in ordered]
    expected = "sha256:" + sha256(encode_snapshot(files)).hexdigest()
    if digest != expected:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return digest, files


def _check_deployment_selectors(
    document: GraphDocument,
    selectors: GraphDeploymentSelectors,
    work: TextBudget,
) -> None:
    graph = document.graph
    work.reserve(1 + 2 * len(graph.id) + len(graph.namespace))
    if (
        graph.id != selectors.route_graph
        or graph.id != selectors.request_graph
        or graph.namespace != selectors.authorized_namespace_name
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)


def _derive(
    text: str,
    admission: ManifestAdmission,
    *,
    selectors: GraphDeploymentSelectors | None = None,
) -> JsonObject:
    _admit_source(text, admission)
    document = read_document(text, admission.source)
    if selectors is not None:
        _check_deployment_selectors(document, selectors, admission.work)
    admission.keep(2)
    records: dict[bytes, JsonObject] = {}
    for path, config in _commands(document, admission):
        width = sum(len(cast(str, segment)) + 3 for segment in path) + 2
        admission.keep(3 * width + 4)
        key = encode_snapshot(path)
        digest, files = _resource_manifest(config, admission)
        records[key] = {"path": path, "resource_set_digest": digest, "resources": files}
    ordered = admission.ordered(records.keys())
    admission.keep(len(ordered) + 2)
    return {
        "interpretation": INTERPRETATION,
        "commands": [records[key] for key in ordered],
    }


def _matches(expected: JsonValue, saved: object, work: TextBudget) -> bool:
    work.reserve(1)
    if type(saved) is not type(expected):
        return False
    if isinstance(expected, dict):
        mapping = cast(dict[object, object], saved)
        return len(expected) == len(mapping) and all(
            _matches(key, other_key, work) and _matches(value, other_value, work)
            for (key, value), (other_key, other_value) in zip(
                expected.items(), mapping.items(), strict=True
            )
        )
    if isinstance(expected, list):
        sequence = cast(list[object], saved)
        return len(expected) == len(sequence) and all(
            _matches(value, other, work)
            for value, other in zip(expected, sequence, strict=True)
        )
    if isinstance(expected, str):
        if len(expected) != len(cast(str, saved)):
            return False
        work.reserve(len(expected))
    return expected == saved


def _manifest_result(
    ir_text: str, saved: object, limits: CommandManifestLimits
) -> DeclaredCommandManifests | GraphValueFailure:
    try:
        admission = ManifestAdmission(limits)
        expected = _derive(ir_text, admission)
        if saved is not _ABSENT and not _matches(expected, saved, admission.work):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        return DeclaredCommandManifests(
            render_object(expected, ManifestTextBudget(admission))
        )
    except GraphValueRejected as rejected:
        return rejected.reason


def build_declared_command_manifests(
    ir_text: str, *, limits: CommandManifestLimits
) -> DeclaredCommandManifests:
    result = _manifest_result(ir_text, _ABSENT, limits)
    if isinstance(result, DeclaredCommandManifests):
        return result
    del ir_text
    raise_safe(GraphValueRejected(result))


def check_declared_command_manifests(
    ir_text: str, saved: object, *, limits: CommandManifestLimits
) -> DeclaredCommandManifests:
    result = _manifest_result(ir_text, saved, limits)
    if isinstance(result, DeclaredCommandManifests):
        return result
    del ir_text, saved
    raise_safe(GraphValueRejected(result))


def _admit_contents(
    contents: tuple[CommandResourceContent, ...], admission: ManifestAdmission
) -> int:
    if type(contents) is not tuple or len(contents) > MAX_FILES:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    total = 0
    for item in contents:
        if type(item) is not CommandResourceContent:
            raise GraphValueRejected(GraphValueFailure.INVALID)
        path, name, data = item.path, item.name, item.data
        if (
            type(path) is not tuple
            or len(path) not in (3, 5)
            or any(type(segment) is not str or not segment for segment in path)
            or type(name) is not str
            or not name
            or type(data) is not bytes
            or len(data) > COMMAND_RESOURCE_MAX_BYTES
        ):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        total += len(data)
        if total > MAX_CONTENT_BYTES:
            raise GraphValueRejected(GraphValueFailure.INVALID)
        name_width = len(name) + sum(len(segment) for segment in path)
        admission.keep(1 + len(path) + 4 * name_width)
    admission.keep(total + 6 * len(contents))
    return total


def _take_content(
    pending: list[CommandResourceContent],
    path: tuple[str, ...],
    name: str,
    admission: ManifestAdmission,
) -> CommandResourceContent:
    for index, item in enumerate(pending):
        width = min(len(name), len(item.name)) + sum(
            min(len(expected), len(supplied))
            for expected, supplied in zip(path, item.path, strict=False)
        )
        admission.work.reserve(1 + len(path) + len(item.path) + 4 * width)
        if item.path == path and item.name == name:
            admission.work.reserve(len(pending) - index)
            return pending.pop(index)
    raise GraphValueRejected(GraphValueFailure.INVALID)


def _verified_contents(
    ir_text: str,
    contents: tuple[CommandResourceContent, ...],
    admission: ManifestAdmission,
    *,
    selectors: GraphDeploymentSelectors | None = None,
) -> list[tuple[CommandResourceContent, str]]:
    total = _admit_contents(contents, admission)
    expected = _derive(ir_text, admission, selectors=selectors)
    if len(contents) != admission.files:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    pending = list(contents)
    ordered: list[tuple[CommandResourceContent, str]] = []
    for command in cast(list[JsonObject], expected["commands"]):
        files = cast(list[JsonObject], command["resources"])
        admission.work.reserve(1)
        if not files:
            continue
        segments = cast(list[str], command["path"])
        admission.keep(len(segments) + 1)
        path = tuple(segments)
        for file in files:
            item = _take_content(pending, path, cast(str, file["name"]), admission)
            if len(item.data) != file["size"]:
                raise GraphValueRejected(GraphValueFailure.INVALID)
            ordered.append((item, cast(str, file["sha256"])))
    admission.work.reserve(total + SHA256_FIXED_WORK * len(ordered))
    for item, expected_digest in ordered:
        if "sha256:" + sha256(item.data).hexdigest() != expected_digest:
            raise GraphValueRejected(GraphValueFailure.INVALID)
    return ordered


def _contents_result(
    ir_text: str,
    contents: tuple[CommandResourceContent, ...],
    limits: CommandManifestLimits,
) -> tuple[CommandResourceContent, ...] | GraphValueFailure:
    try:
        admission = ManifestAdmission(limits)
        ordered = _verified_contents(ir_text, contents, admission)
        return tuple(item for item, _ in ordered)
    except GraphValueRejected as rejected:
        return rejected.reason


def verify_graph_command_contents(
    ir_text: str,
    contents: tuple[CommandResourceContent, ...],
    *,
    limits: CommandManifestLimits,
) -> tuple[CommandResourceContent, ...]:
    result = _contents_result(ir_text, contents, limits)
    if isinstance(result, tuple):
        return result
    del ir_text, contents
    raise_safe(GraphValueRejected(result))


def _stage_store_id(
    storage_identity: StorageIdentity | None, admission: ManifestAdmission
) -> str:
    if type(storage_identity) is not StorageIdentity:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    version: object = getattr(storage_identity, "version", None)
    store_id: object = getattr(storage_identity, "store_id", None)
    if (
        type(version) is not int
        or version != 1
        or type(store_id) is not str
        or not 1 <= len(store_id) <= 256
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    admission.keep(4 * len(store_id))
    try:
        return STORE_IDENTIFIER.validate_python(store_id)
    except ValidationError:
        raise GraphValueRejected(GraphValueFailure.INVALID) from None


def _group_verified_contents(
    verified: list[tuple[CommandResourceContent, str]],
    store_id: str,
    admission: ManifestAdmission,
) -> tuple[PreparedCommandStageGroup, ...]:
    admission.keep(1)
    groups: list[_StageGroupParts] = []
    for ordinal, (item, digest) in enumerate(verified):
        admission.keep(1 + len(digest))
        key = digest.encode("ascii")
        for group in groups:
            admission.work.reserve(1 + len(key))
            if group.key != key:
                continue
            admission.work.reserve(
                1 + len(group.ordinals) + min(len(group.data), len(item.data))
            )
            if group.data != item.data:
                raise GraphValueRejected(GraphValueFailure.INVALID)
            group.ordinals.append(ordinal)
            break
        else:
            admission.keep(4)
            admission.work.reserve(len(groups))
            groups.append(_StageGroupParts(key, item.data, [ordinal]))

    admission.admit_sort(len(groups))
    groups.sort(
        key=cmp_to_key(lambda left, right: admission.compare_keys(left.key, right.key))
    )
    admission.keep(1 + len(groups))
    result: list[PreparedCommandStageGroup] = []
    for group in groups:
        admission.keep(len(group.key) + 4 + len(group.ordinals))
        admission.work.reserve(len(result))
        result.append(
            PreparedCommandStageGroup(
                store_id, group.key.decode("ascii"), group.data, tuple(group.ordinals)
            )
        )
    admission.keep(1 + len(result))
    return tuple(result)


def _stage_groups_result(
    ir_text: str,
    contents: tuple[CommandResourceContent, ...],
    storage_identity: StorageIdentity | None,
    limits: CommandManifestLimits,
    selectors: GraphDeploymentSelectors | None,
) -> tuple[PreparedCommandStageGroup, ...] | GraphValueFailure:
    try:
        admission = ManifestAdmission(limits)
        if selectors is not None and (
            type(selectors) is not GraphDeploymentSelectors
            or any(
                type(value) is not str
                or not 1 <= len(value) <= MAX_GRAPH_SELECTOR_CHARS
                for value in (
                    getattr(selectors, "authorized_namespace_name", None),
                    getattr(selectors, "route_graph", None),
                    getattr(selectors, "request_graph", None),
                )
            )
        ):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        verified = _verified_contents(ir_text, contents, admission, selectors=selectors)
        if not verified:
            return ()
        return _group_verified_contents(
            verified, _stage_store_id(storage_identity, admission), admission
        )
    except GraphValueRejected as rejected:
        return rejected.reason


def prepare_graph_command_stage_groups(
    ir_text: str,
    contents: tuple[CommandResourceContent, ...],
    *,
    storage_identity: StorageIdentity | None,
    limits: CommandManifestLimits,
    selectors: GraphDeploymentSelectors | None = None,
) -> tuple[PreparedCommandStageGroup, ...]:
    result = _stage_groups_result(
        ir_text, contents, storage_identity, limits, selectors
    )
    if isinstance(result, tuple):
        return result
    del ir_text, contents, storage_identity, selectors
    raise_safe(GraphValueRejected(result))
