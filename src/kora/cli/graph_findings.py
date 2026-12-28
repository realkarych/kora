from kora.client.documents import NAMESPACE, GraphDeployment
from kora.ir.deployment_checks import HARNESS_HINT, SECRETS_HINT
from kora.ir.diagnostics import Diagnostic
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import (
    CYCLE_HINT,
    INPUT_HINT,
    JOIN_HINT,
    PROJECT_PATH,
    SELECTION_HINT,
    project_hint,
)


def _node_at(document: JsonObject, prefix: tuple[str | int, ...]) -> JsonObject | None:
    value: JsonValue = document
    for name in prefix:
        if (
            not isinstance(name, str)
            or not NAMESPACE.fullmatch(name)
            or not isinstance(value, dict)
        ):
            return None
        value = value.get(name)
    return value if isinstance(value, dict) else None


def _project_hint(node: JsonObject, hint: str | None) -> str | None:
    outputs = node.get("outputs")
    if not hint or not isinstance(outputs, dict) or len(outputs) != 2:
        return None
    for output in outputs.values():
        if not isinstance(output, dict) or output.get("type") != "StructuredOutput":
            continue
        schema = output.get("schema")
        if not isinstance(schema, dict):
            continue
        properties = schema.get("properties")
        if isinstance(properties, dict) and any(
            hint == project_hint(field, schema) for field in properties
        ):
            return hint
    return None


def graph_context(deployment: GraphDeployment, finding: Diagnostic) -> list[str]:
    path = finding.path
    if path == ("secrets",) and finding.hint == SECRETS_HINT:
        return ["secrets", SECRETS_HINT]
    if path is None or finding.node is None:
        return []
    if path[:2] == ("graph", "nodes"):
        depth = 3
    elif path[:2] == ("graph", "subgraphs") and path[3:4] == ("nodes",):
        depth = 5
    else:
        return []
    if len(path) < depth or path[depth - 1] != finding.node:
        return []
    node = _node_at(deployment.request.ir, path[:depth])
    if node is None:
        return []
    suffix = path[depth:]
    hint = None
    match suffix:
        case ("inputs", str(port), *rest) if rest in (
            [],
            ["from"],
            ["output"],
            ["path"],
        ):
            if _node_at(node, ("inputs", port)) is None:
                return []
            if finding.hint in (INPUT_HINT, SELECTION_HINT, CYCLE_HINT):
                hint = finding.hint
        case _ if finding.code == "API003" and suffix in (
            ("kind",),
            ("config",),
            ("config", "tool_policy"),
        ):
            pass
        case ("config", "harness") if finding.code == "IR018":
            hint = HARNESS_HINT
        case ("trigger_rule",) if finding.hint == JOIN_HINT:
            hint = JOIN_HINT
        case _ if suffix == PROJECT_PATH:
            hint = _project_hint(node, finding.hint)
        case ():
            if finding.hint == CYCLE_HINT:
                hint = CYCLE_HINT
        case _:
            return []
    label = "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}" for part in path
    )[1:]
    location = finding.location
    if location:
        if deployment.yaml_lines is not None and location.file == "<yaml>":
            label += f" (YAML line {location.line})"
        elif (
            location.file == "<source>" and node.get("source") == location.model_dump()
        ):
            label += f" (source line {location.line})"
    return [label, hint] if hint else [label]
