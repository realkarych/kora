import json
import os
import re
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import cast

from pydantic import ValidationError

from kora.ir.vcs_ref_json import finite_float, refuse_constant, unique_object
from kora.models.graphs import DeployRequest

MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
NAMESPACE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class DocumentProblem(StrEnum):
    UNREADABLE = "unreadable"
    TOO_LARGE = "too_large"
    NOT_JSON = "not_json"
    NOT_YAML = "not_yaml"
    NOT_A_GRAPH = "not_a_graph"


class GraphDocumentError(ValueError):
    def __init__(
        self,
        problem: DocumentProblem,
        *,
        missing: bool = False,
        position: tuple[int, int] | None = None,
    ) -> None:
        super().__init__(problem.value)
        self.problem = problem
        self.missing = missing
        self.position = position


@dataclass(frozen=True, slots=True)
class GraphDeployment:
    namespace: str
    request: DeployRequest


def _regular_file_bytes(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise GraphDocumentError(DocumentProblem.UNREADABLE)
        chunks: list[bytes] = []
        remaining = MAX_DOCUMENT_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _decode(text: str, yaml: bool) -> object:
    try:
        return json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
            parse_float=finite_float,
        )
    except json.JSONDecodeError as error:
        if yaml:
            return _decode_yaml(text)
        raise GraphDocumentError(
            DocumentProblem.NOT_JSON, position=(error.lineno, error.colno)
        ) from None
    except (ValueError, RecursionError) as error:
        if yaml and isinstance(error, ValueError):
            _decode_yaml(text)
        problem = DocumentProblem.NOT_YAML if yaml else DocumentProblem.NOT_JSON
        raise GraphDocumentError(problem) from None


def _decode_yaml(text: str) -> object:
    from kora.client.yaml_document import YamlDocumentError, read_yaml_document

    try:
        return read_yaml_document(text)
    except YamlDocumentError as error:
        raise GraphDocumentError(
            DocumentProblem.NOT_YAML, position=error.position
        ) from None
    except (ValueError, RecursionError):
        raise GraphDocumentError(DocumentProblem.NOT_YAML) from None


def _parsed(path: Path, yaml: bool) -> object:
    try:
        data = _regular_file_bytes(path)
    except FileNotFoundError:
        raise GraphDocumentError(DocumentProblem.UNREADABLE, missing=True) from None
    except (OSError, ValueError):
        raise GraphDocumentError(DocumentProblem.UNREADABLE) from None
    if len(data) > MAX_DOCUMENT_BYTES:
        raise GraphDocumentError(DocumentProblem.TOO_LARGE)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        problem = DocumentProblem.NOT_YAML if yaml else DocumentProblem.NOT_JSON
        raise GraphDocumentError(problem) from None
    return _decode(text, yaml)


def _check_request_size(request: DeployRequest) -> None:
    try:
        body = json.dumps(
            request.model_dump(mode="json"),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (ValueError, RecursionError):
        raise GraphDocumentError(DocumentProblem.NOT_A_GRAPH) from None
    if len(body) > MAX_DOCUMENT_BYTES:
        raise GraphDocumentError(DocumentProblem.TOO_LARGE)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GraphDocumentError(DocumentProblem.NOT_A_GRAPH)
    return cast("dict[str, object]", value)


def read_graph_deployment(path: Path) -> GraphDeployment:
    yaml = path.suffix.lower() in (".yaml", ".yml")
    return graph_deployment(_parsed(path, yaml), check_size=yaml)


def graph_deployment(value: object, *, check_size: bool = True) -> GraphDeployment:
    document = _object(value)
    graph = _object(document.get("graph"))
    identifier = graph.get("id")
    namespace = graph.get("namespace")
    if not isinstance(namespace, str) or NAMESPACE.fullmatch(namespace) is None:
        raise GraphDocumentError(DocumentProblem.NOT_A_GRAPH)
    try:
        request = DeployRequest.model_validate(
            {"graph": identifier, "ir": document, "resources": []}
        )
    except ValidationError:
        raise GraphDocumentError(DocumentProblem.NOT_A_GRAPH) from None
    if check_size:
        _check_request_size(request)
    return GraphDeployment(namespace, request)
