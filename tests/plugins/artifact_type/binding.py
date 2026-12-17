from typing import cast

from kora.ir.json import JsonObject, JsonValue
from kora.protocols.artifact_type import BuiltinArtifactTypeBinding


def nested(document: JsonObject, name: str) -> JsonObject:
    return cast("JsonObject", document[name])


def changed_descriptor(
    supplied: BuiltinArtifactTypeBinding, path: tuple[str, ...], value: JsonValue
) -> BuiltinArtifactTypeBinding:
    target = supplied.revision_descriptor
    for name in path[:-1]:
        target = nested(target, name)
    target[path[-1]] = value
    return supplied


def descriptor_paths(
    value: JsonObject, prefix: tuple[str, ...] = ()
) -> list[tuple[str, ...]]:
    result: list[tuple[str, ...]] = []
    for name, item in value.items():
        path = (*prefix, name)
        if isinstance(item, dict):
            result.extend(descriptor_paths(item, path))
        else:
            result.append(path)
    return result
