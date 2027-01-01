import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter
from itertools import chain
from typing import Literal

from pydantic import MISSING

from kora.ir.agent_chain import literal_agent_config, literal_parameter
from kora.ir.agent_workspace import (
    PERSONAL_HARNESSES,
    is_pinned_command_workspace,
    trusted_command,
    trusted_command_issue,
)
from kora.ir.config import Retry
from kora.ir.declarations import InputRef
from kora.ir.feedback import (
    FEEDBACK_COMMAND,
    REPORT_FILE,
    ReportTarget,
    report_branch,
    report_join,
    valid_comparison_schema,
    valid_feedback_node,
    valid_feedback_topics,
)
from kora.ir.json import JsonObject, JsonValue
from kora.ir.link_cycles import cyclic_vertices
from kora.ir.node import ErrorClass
from kora.ir.personal_extensions import (
    EXTENSIONS,
    PersonalExtension,
    PublicationSpec,
    extension_spec,
)
from kora.ir.schema_keywords import SIMPLE_TYPES
from kora.ir.topology import (
    AgentNode,
    BranchNode,
    CommandNode,
    Graph,
    Node,
    Subgraph,
    SubgraphNode,
)
from kora.ir.transforms import (
    InvalidTransform,
    path_text,
    references,
    strings,
    validate_spec,
)
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json

MAX_ATTEMPTS = 3
DEFAULT_RETRY = (
    ErrorClass.ATTEMPT_FAILED,
    ErrorClass.ARTIFACT_INVALID,
    ErrorClass.TIMEOUT,
    ErrorClass.HARNESS_ERROR,
)
RETRYABLE = (*DEFAULT_RETRY, ErrorClass.COMMAND_FAILED)
MAX_NODES = 32
MAX_EXPANDED_NODES = MAX_NODES + 2 * 65
MAX_PORTS = 32
FAIL_ATTEMPT = "$fail_attempt"
RULES = ("all_success", "none_failed_min_one_success", "one_success")
BUILTIN = "kora-builtin"
PROJECT_PATH = ("config", "cmd", 2)
INPUT_HINT = "Check the input's producer and declared StructuredOutput port."
SELECTION_HINT = "Check the selected path against the input schema."
JOIN_HINT = (
    "For branch alternatives, set trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS "
    "or trigger_rule=TriggerRule.ONE_SUCCESS. Otherwise use required inputs."
)
CYCLE_HINT = "Check the input bindings and branch targets for a reverse dependency."


class InvalidProjectField(InvalidTransform):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _invalid_project_field(ports: list[str], spec: JsonObject) -> str | None:
    if not ports or len(ports) != len(set(ports)) or len(spec) > 128:
        return None
    for field, expression in spec.items():
        try:
            validate_spec("project", {field: expression}, ports)
        except InvalidTransform:
            return field
    return None


def project_hint(field: str, schema: JsonObject) -> str:
    properties = schema.get("properties")
    target = "the Project fields"
    if (
        isinstance(properties, dict)
        and isinstance(properties.get(field), dict)
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", field)
    ):
        target = f"Project field {field}"
    return f"Check {target} against the declared inputs and output schema."


def list_schema(*, include_indices: bool = False) -> JsonObject:
    properties: JsonObject = {"items": {"type": "array"}}
    required: list[JsonValue] = ["items"]
    if include_indices:
        properties["indices"] = {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
        }
        required.append("indices")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
    }


def builtin_config(op: str, ports: list[str], spec: JsonObject) -> JsonObject:
    try:
        if op in EXTENSIONS:
            extension = extension_spec(op, spec)
            if (
                isinstance(extension, PublicationSpec)
                and extension.dedup_key
                and extension.dedup_key.startswith("inputs.")
                and extension.dedup_key.split(".")[1] not in ports
            ):
                raise InvalidTransform(
                    "Use a declared input for the deduplication key."
                )
            if not ports or len(ports) != len(set(ports)):
                raise InvalidTransform("Declare distinct extension inputs.")
        else:
            validate_spec(op, spec, ports)
    except InvalidTransform as error:
        if (
            op == "project"
            and (field := _invalid_project_field(ports, spec)) is not None
        ):
            raise InvalidProjectField(field, str(error)) from None
        raise
    payload = canonical_bytes({"ports": list(ports), "spec": spec})
    if len(payload) > 65536:
        raise InvalidTransform("Keep the transform specification within 64 KiB.")
    return {
        "cmd": [BUILTIN, op, payload.decode()],
        "workspace": {"repo": "local"},
        "output_file": REPORT_FILE,
    }


def builtin_operation(config: JsonObject) -> tuple[str, list[str], JsonObject]:
    command = config.get("cmd")
    if not isinstance(command, list) or len(command) != 3:
        raise InvalidTransform("Use a built-in transform.")
    name, op, encoded = command
    if name != BUILTIN or not isinstance(op, str) or not isinstance(encoded, str):
        raise InvalidTransform("Use a built-in transform.")
    payload = decode_strict_json(encoded.encode(), 65536, 16)
    if not isinstance(payload, dict) or not isinstance(
        spec := payload.get("spec"), dict
    ):
        raise InvalidTransform("Declare a canonical transform specification.")
    ports = strings(payload.get("ports"))
    if config != builtin_config(op, ports, spec):
        raise InvalidTransform("Use only the fixed built-in command configuration.")
    return op, ports, spec


def personal_extension(config: JsonObject) -> PersonalExtension | None:
    cmd = config.get("cmd")
    if (
        not isinstance(cmd, list)
        or len(cmd) != 3
        or cmd[0] != BUILTIN
        or cmd[1] not in EXTENSIONS
    ):
        return None
    op, _, spec = builtin_operation(config)
    return extension_spec(op, spec)


def legacy_parameter(graph: Graph) -> str | None:
    if len(graph.nodes) not in (1, 2):
        return None
    for name, node in graph.nodes.items():
        if isinstance(node, AgentNode):
            key = literal_parameter(node)
            if len(graph.nodes) == 1:
                return key
            if key == "data" and any(
                valid_feedback_node(other, name) for other in graph.nodes.values()
            ):
                return key
    return None


def general_graph(graph: Graph) -> bool:
    nodes = tuple(graph.nodes.values())
    if any(isinstance(node, SubgraphNode) for node in nodes):
        return graph.subgraphs is not MISSING and all(
            isinstance(node, AgentNode | CommandNode | BranchNode | SubgraphNode)
            for node in nodes
        )
    if any(node.retry is not MISSING for node in nodes) and all(
        isinstance(node, (AgentNode, CommandNode, BranchNode)) for node in nodes
    ):
        return True
    commands = [node for node in nodes if isinstance(node, CommandNode)]
    if any(
        node.config.cmd[0] == BUILTIN or node.config.timeout_seconds is not MISSING
        for node in commands
    ):
        return True
    if any(
        not isinstance(node, AgentNode | BranchNode | CommandNode) for node in nodes
    ):
        return False
    if commands:
        if any(node.config.cmd != FEEDBACK_COMMAND for node in commands):
            return False
        if report_join(graph) is not None or report_branch(graph) is not None:
            return False
        return legacy_parameter(graph) is None
    if len(nodes) > 1:
        return True
    node = next(iter(graph.nodes.values()))
    return (
        isinstance(node, AgentNode)
        and node.config.harness in PERSONAL_HARNESSES
        and node.config.output_schema is not MISSING
        and legacy_parameter(graph) is None
        and (
            node.trigger_rule is not MISSING
            or any(entry.type == "VcsRef" for entry in node.outputs.values())
            or "summary" not in node.outputs
            or (
                node.inputs is not MISSING
                and any(
                    key != "data" or value.path is not MISSING
                    for key, value in node.inputs.items()
                )
            )
        )
    )


def projected_schema(schema: JsonObject, path: str) -> JsonObject:
    for key in path_text(path).split("."):
        fields = schema.get("properties")
        if schema.get("type", "object") != "object":
            raise InvalidTransform("Expected an object along the selected path.")
        if isinstance(fields, dict) and isinstance(child := fields.get(key), dict):
            schema = child
        elif fields is not None or schema.get("additionalProperties") is False:
            raise InvalidTransform("Unknown field in the selected path.")
        else:
            additional = schema.get("additionalProperties")
            schema = additional if isinstance(additional, dict) else {}
    return schema


class InvalidInputField(InvalidTransform):
    def __init__(self, field: Literal["from", "output", "path"], message: str) -> None:
        super().__init__(message)
        self.field = field


def input_schema(
    graph: Graph | Subgraph, ref: InputRef, params: JsonObject | MISSING
) -> JsonObject:
    if ref.type != "StructuredOutput" or ref.from_ is MISSING:
        raise InvalidTransform("Bind a StructuredOutput producer.")
    schema: JsonObject | MISSING
    if ref.from_ == "$params":
        if ref.output is not MISSING or ref.optional is True:
            raise InvalidTransform(
                "Use a required parameter binding without an output."
            )
        schema = {} if params is MISSING else params
    else:
        producer = graph.nodes.get(ref.from_)
        if not isinstance(producer, AgentNode | CommandNode | SubgraphNode):
            raise InvalidInputField("from", "Bind an agent or command output.")
        if ref.output is MISSING or producer.outputs is MISSING:
            raise InvalidInputField("output", "Bind an agent or command output.")
        output = producer.outputs.get(ref.output)
        if output is None or output.type != "StructuredOutput":
            raise InvalidInputField("output", "Bind a declared StructuredOutput port.")
        schema = (
            producer.config.output_schema
            if isinstance(producer, AgentNode)
            else output.schema_
        )
        if schema is MISSING:
            if (
                isinstance(producer, CommandNode)
                and producer.config.cmd == FEEDBACK_COMMAND
            ):
                schema = {"type": "object"}
            else:
                raise InvalidTransform("Declare an output schema.")
    if ref.path is MISSING:
        return schema
    try:
        return projected_schema(schema, ref.path)
    except InvalidTransform as error:
        raise InvalidInputField("path", str(error)) from None


def _field(schema: JsonObject, name: str) -> JsonObject:
    fields = schema.get("properties")
    if isinstance(fields, dict) and isinstance(child := fields.get(name), dict):
        return child
    additional = schema.get("additionalProperties")
    if additional is False:
        raise InvalidTransform("Unknown field in the output schema.")
    return additional if isinstance(additional, dict) else {}


def _schema_types(schema: JsonObject) -> frozenset[str]:
    declared = schema.get("type")
    if isinstance(declared, str):
        possible = {declared}
    elif isinstance(declared, list):
        possible = {item for item in declared if isinstance(item, str)}
    else:
        alternatives = schema.get("anyOf")
        if not isinstance(alternatives, list):
            return SIMPLE_TYPES
        possible = set[str]()
        for option in alternatives:
            if not isinstance(option, dict):
                return SIMPLE_TYPES
            possible.update(_schema_types(option))
    if "number" in possible:
        possible.add("integer")
    return frozenset(possible)


def _check_type(
    schema: JsonObject, actual: str | JsonObject, *, unused: bool = False
) -> None:
    if unused:
        if not isinstance(schema.get("type"), str | list):
            return
        if isinstance(actual, dict) and not isinstance(actual.get("type"), str):
            return
    expected = _schema_types(schema)
    kinds = {actual} if isinstance(actual, str) else _schema_types(actual)
    if kinds.isdisjoint(expected):
        raise InvalidTransform("Projected field type does not match the output schema.")


def _literal_type(value: JsonValue) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if value is None:
        return "null"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    return "integer" if isinstance(value, int) or value.is_integer() else "number"


def _check_literal(schema: JsonObject, value: JsonValue, *, unused: bool) -> None:
    _check_type(schema, _literal_type(value), unused=unused)
    if isinstance(value, dict):
        for name, child in value.items():
            _check_literal(_field(schema, name), child, unused=unused)
    elif isinstance(value, list):
        prefix = schema.get("prefixItems")
        tail = schema.get("items")
        for index, item in enumerate(value):
            entry = (
                prefix[index]
                if isinstance(prefix, list) and index < len(prefix)
                else tail
            )
            if entry is False:
                raise InvalidTransform("The output schema forbids this array element.")
            if isinstance(entry, dict):
                _check_literal(entry, item, unused=unused)


def _check_row(row: JsonObject, key: JsonValue) -> None:
    if row.get("type") == "string":
        return
    field = projected_schema(row, path_text(key))
    if field.get("type") not in (None, "string"):
        raise InvalidTransform("Expected a string identifier or grouping key.")


def _check_input_rows(schema: JsonObject, port: str, op: str, spec: JsonObject) -> None:
    if schema.get("type") not in (None, "array"):
        raise InvalidTransform("Expected array inputs. Select the list field.")
    prefix = schema.get("prefixItems")
    rows = [schema.get("items"), *(prefix if isinstance(prefix, list) else [])]
    for row in rows:
        if not isinstance(row, dict):
            continue
        if op == "compare" or "coverage" in spec:
            _check_row(row, spec.get("id", "id"))
        if port == spec.get("coverage"):
            continue
        for key in ("dedup_by", "group_count", "distinct_count"):
            if key in spec:
                _check_row(row, spec[key])


def check_operation_types(
    op: str,
    spec: JsonObject,
    schemas: dict[str, JsonObject],
    schema: JsonObject,
    *,
    skipped: bool = False,
    absent_ports: frozenset[str] = frozenset(),
) -> None:
    if op in EXTENSIONS:
        if extension_spec(op, spec).output_schema != schema:
            raise InvalidTransform("The extension output must match its schema.")
        return
    if op == "project":
        for field, expression in spec.items():
            try:
                target = _field(schema, field)
                if isinstance(expression, dict) and "literal" in expression:
                    _check_literal(target, expression["literal"], unused=skipped)
                for path in references(expression):
                    port, _, suffix = path.partition(".")
                    value = (
                        projected_schema(schemas[port], suffix)
                        if suffix
                        else schemas[port]
                    )
                    unused = skipped or (
                        isinstance(expression, dict)
                        and "coalesce" in expression
                        and port in absent_ports
                    )
                    _check_type(target, value, unused=unused)
            except InvalidTransform as error:
                raise InvalidProjectField(field, str(error)) from None
        return
    if op == "collect":
        if spec.get("include_indices") is True and schema != list_schema(
            include_indices=True
        ):
            raise InvalidTransform("The collector output must match its schema.")
        return
    if op in ("rank", "scatter"):
        return
    if spec.get("mode") == "winner":
        for value in schemas.values():
            if value.get("type") == "object" or "properties" in value:
                value = projected_schema(value, path_text(spec.get("score", "score")))
            if value.get("type") not in (None, "integer", "number"):
                raise InvalidTransform("Expected a numeric candidate score.")
        return
    for port, value in schemas.items():
        _check_input_rows(value, port, op, spec)
    if op == "merge":
        _check_type(_field(schema, path_text(spec.get("field", "items"))), "array")
        for key, kind in (("group_count", "object"), ("distinct_count", "integer")):
            if key in spec:
                _check_type(_field(schema, key), kind)


def target_groups(node: BranchNode) -> tuple[tuple[str, ...], ...]:
    config = node.config
    if config.else_ is MISSING or not config.else_:
        raise InvalidTransform("Declare a branch default.")
    return (*(case.to for case in config.cases), config.else_)


def _feedback(graph: Graph | Subgraph, name: str, node: CommandNode) -> None:
    if node.inputs is MISSING:
        raise InvalidTransform("Declare the feedback inputs.")
    producers: list[tuple[str, str]] = []
    for key, ref in node.inputs.items():
        if key == "data":
            continue
        if ref.from_ is MISSING or not isinstance(
            agent := graph.nodes.get(ref.from_), AgentNode
        ):
            raise InvalidTransform("Use complete agent summaries for feedback.")
        if key in ("left", "right") and agent.retry is not MISSING:
            raise InvalidTransform(
                "Keep the installed comparison's producers on a single attempt."
            )
        if key == "groups":
            if not valid_feedback_topics(agent):
                raise InvalidTransform("Require supported feedback topics.")
        elif not valid_comparison_schema(agent.config.output_schema):
            raise InvalidTransform("Require an ids array of strings.")
        producers.append((key, ref.from_))
    roles = {key for key, _ in producers}
    if (
        roles not in ({"groups"}, {"matches"}, {"suggestions"}, {"left", "right"})
        or len({source for _, source in producers}) != len(producers)
        or node.model_dump(
            mode="json", by_alias=True, exclude={"description", "source", "depends_on"}
        )
        != ReportTarget(name, tuple(producers)).declaration()
    ):
        raise InvalidTransform("Use the installed feedback report bindings.")


def personal_retry(retry: Retry) -> bool:
    return (
        retry.max_attempts is not MISSING
        and 1 <= retry.max_attempts <= MAX_ATTEMPTS
        and retry.model_dump().keys() <= {"max_attempts", "retry_on"}
        and (
            retry.retry_on is MISSING
            or all(item in RETRYABLE for item in retry.retry_on)
        )
    )


@dataclass(frozen=True, slots=True)
class DagIssue:
    name: str
    message: str
    path: tuple[str | int, ...] = ()
    hint: str | None = None
    body_node: tuple[str, str] | None = None


def _validate_node(
    graph: Graph | Subgraph,
    name: str,
    node: Node,
    controlled: dict[str, str],
    params: JsonObject | MISSING,
    *,
    replay_skipped: frozenset[str],
) -> DagIssue | None:
    if isinstance(node, SubgraphNode):
        if not isinstance(graph, Graph) or not node.model_dump().keys() <= {
            "source",
            "description",
            "kind",
            "outputs",
            "config",
        }:
            raise InvalidTransform("Use a top-level subgraph without overrides.")
        return None
    if not isinstance(node, AgentNode | CommandNode | BranchNode):
        raise InvalidTransform("Use agents, built-in transforms and branches.")
    collector = is_builtin(node, "collect")
    if node.inputs is MISSING or not 1 <= len(node.inputs) <= (
        65 if collector else MAX_PORTS
    ):
        raise InvalidTransform("Declare 1 to 32 named inputs.")
    if node.trigger_rule is not MISSING and node.trigger_rule not in RULES:
        raise InvalidTransform("Unsupported personal trigger rule.")
    if not node.model_dump(mode="json", by_alias=True).keys() <= {
        "source",
        "description",
        "kind",
        "inputs",
        "outputs",
        "config",
        "depends_on",
        "trigger_rule",
        "retry",
        "attempt_invariant",
    }:
        raise InvalidTransform("Unsupported personal node configuration.")
    if node.retry is not MISSING and (
        isinstance(node, BranchNode) or not personal_retry(node.retry)
    ):
        raise InvalidTransform(
            "Use only a bounded personal retry on an agent or transform."
        )
    if node.attempt_invariant is not MISSING and (
        not isinstance(graph, Subgraph)
        or node.attempt_invariant is not True
        or isinstance(node, BranchNode)
        or name in controlled
        or any(
            ref.from_ != "$params"
            and (
                ref.from_ is MISSING
                or ref.from_ not in graph.nodes
                or graph.nodes[ref.from_].attempt_invariant is not True
            )
            for ref in node.inputs.values()
        )
    ):
        raise InvalidTransform(
            "An invariant must depend only on parameters or invariant steps in a body."
        )
    if node.depends_on != ((controlled[name],) if name in controlled else MISSING):
        raise InvalidTransform("Only a branch can add a control dependency.")
    schemas: dict[str, JsonObject] = {}
    extension = (
        personal_extension(node.config.model_dump(mode="json", by_alias=True))
        if isinstance(node, CommandNode)
        else None
    )
    publishing = isinstance(extension, PublicationSpec)
    if (
        isinstance(extension, PublicationSpec)
        and extension.mode == "live"
        and extension.destination.startswith("github:")
    ):
        if "change" not in node.inputs or node.inputs["change"].type != "VcsRef":
            raise InvalidTransform("Bind a verified change for a live draft.")
        for port, ref in node.inputs.items():
            check = graph.nodes.get(ref.from_) if isinstance(ref.from_, str) else None
            command = isinstance(check, CommandNode) and trusted_command(
                check.config.model_dump(mode="json", by_alias=True)
            )
            if (port in ("verification", "check", "checks") and not command) or (
                command and ref.path is not MISSING
            ):
                raise InvalidTransform("Bind the complete trusted verification report.")
    for port, ref in node.inputs.items():
        if ref.optional is True and node.trigger_rule not in RULES[1:]:
            return DagIssue(
                name,
                "Optional branch alternatives require a join trigger rule.",
                ("trigger_rule",),
                JOIN_HINT,
            )
        if ref.type == "VcsRef":
            producer = (
                graph.nodes.get(ref.from_) if isinstance(ref.from_, str) else None
            )
            if (
                not isinstance(producer, AgentNode)
                or port != "change"
                or ref.output != "change"
                or "change" not in producer.outputs
                or producer.outputs["change"].type != "VcsRef"
                or ref.optional is True
                or ref.path is not MISSING
                or not isinstance(node, (AgentNode, CommandNode))
                or not publishing
                and (
                    node.config.workspace.from_ref != "inputs.change"
                    or (producer.config.workspace.repo, producer.config.workspace.rev)
                    != (node.config.workspace.repo, node.config.workspace.rev)
                )
            ):
                raise InvalidTransform(
                    "Bind the required change from the same repository and revision."
                )
            schemas[port] = {"type": "object"}
            continue
        try:
            schemas[port] = input_schema(graph, ref, params)
        except InvalidInputField as error:
            hint = SELECTION_HINT if error.field == "path" else INPUT_HINT
            return DagIssue(name, str(error), ("inputs", port, error.field), hint)
        except InvalidTransform as error:
            return DagIssue(name, str(error), ("inputs", port), INPUT_HINT)
    if (
        isinstance(node, (AgentNode, CommandNode))
        and node.config.workspace.from_ref is not MISSING
        and ("change" not in node.inputs or node.inputs["change"].type != "VcsRef")
    ):
        raise InvalidTransform("Bind the workspace to a declared change.")
    if isinstance(node, AgentNode):
        if not literal_agent_config(node, named=True):
            raise InvalidTransform(
                "Use a literal local agent prompt and object schema within 64 KiB."
            )
    elif isinstance(node, BranchNode):
        if (
            node.outputs is not MISSING
            or node.config.else_reason
            != ("'attempt_failed'" if node.config.else_ == (FAIL_ATTEMPT,) else MISSING)
            or any(
                case.reason
                != ("'attempt_failed'" if case.to == (FAIL_ATTEMPT,) else MISSING)
                for case in node.config.cases
            )
            or any(
                ref.optional is True or ref.from_ == "$params"
                for ref in node.inputs.values()
            )
        ):
            raise InvalidTransform("Bind required upstream outputs to the branch.")
    elif node.config.cmd == FEEDBACK_COMMAND:
        _feedback(graph, name, node)
    else:
        structured = [
            output
            for output in node.outputs.values()
            if output.type == "StructuredOutput"
        ]
        if (
            len(node.outputs) != 2
            or len(structured) != 1
            or structured[0].collect is not MISSING
            or structured[0].schema_ is MISSING
            or structured[0].schema_.get("type") != "object"
            or len(structured[0].model_dump_json().encode()) > 65536
            or node.outputs["result"].model_dump() != {"type": "CommandResult"}
        ):
            raise InvalidTransform(
                "Declare one structured output with an object schema within 64 KiB."
            )
        if node.config.timeout_seconds is not MISSING and is_pinned_command_workspace(
            node.config.workspace
        ):
            issue = trusted_command_issue(node.config)
            if issue is not None:
                raise InvalidTransform(issue)
            return None
        raw = node.config.model_dump(mode="json", by_alias=True)
        try:
            op, ports, spec = builtin_operation(raw)
            if op in EXTENSIONS and (
                isinstance(graph, Subgraph)
                or node.retry is not MISSING
                and (op != "step" or spec.get("effect") == "non_idempotent_write")
            ):
                raise InvalidTransform(
                    "Use a top-level extension and retry only safe steps."
                )
            if set(ports) != schemas.keys():
                raise InvalidTransform(
                    "The ordered ports must match the declared inputs."
                )
            if op not in ("project", "collect") and any(
                ref.optional is True for ref in node.inputs.values()
            ):
                raise InvalidTransform("Merge and compare require every input.")
            absent = frozenset(
                port
                for port, ref in node.inputs.items()
                if ref.optional is True and ref.from_ in replay_skipped
            )
            check_operation_types(
                op,
                spec,
                schemas,
                structured[0].schema_,
                skipped=name in replay_skipped,
                absent_ports=absent,
            )
        except InvalidProjectField as error:
            return DagIssue(
                name,
                str(error),
                PROJECT_PATH,
                project_hint(error.field, structured[0].schema_),
            )
    return None


def is_builtin(node: Node, op: str) -> bool:
    return isinstance(node, CommandNode) and node.config.cmd[:2] == (BUILTIN, op)


def _binds_structured(
    ref: InputRef, source: str, producer: AgentNode | CommandNode
) -> bool:
    return (
        ref.from_ == source
        and ref.type == "StructuredOutput"
        and ref.output is not MISSING
        and ref.output in producer.outputs
        and producer.outputs[ref.output].type == "StructuredOutput"
    )


def mapped_nodes(
    graph: Graph | Subgraph, *, require_complete_batch: bool = False
) -> dict[str, str]:
    mapped: dict[str, str] = {}
    collectors: set[str] = set()
    for name, node in graph.nodes.items():
        if not isinstance(node, CommandNode) or not is_builtin(node, "scatter"):
            continue
        _, ports, spec = builtin_operation(
            node.config.model_dump(mode="json", by_alias=True)
        )
        owner = str(spec["wrapper"])
        count = spec["limit"]
        collector = graph.nodes.get(owner)
        if (
            not isinstance(graph, Graph)
            or not isinstance(count, int)
            or name != owner + "__batch"
            or collector is None
            or not is_builtin(collector, "collect")
            or collector.inputs is MISSING
            or node.inputs is MISSING
            or ports != ["items"]
        ):
            raise InvalidTransform("Bind a bounded fan out to its collector.")
        _, _, options = builtin_operation(
            collector.config.model_dump(mode="json", by_alias=True)
        )
        expected_options: JsonObject = {
            "limit": count,
            "skip_failures": spec["skip_failures"],
        }
        if options.get("include_indices") is True:
            expected_options["include_indices"] = True
        uses_new_options = "commit_on" in spec or "include_indices" in options
        batch_link = collector.inputs.get("batch")
        if (
            options != expected_options
            or collector.trigger_rule
            != (
                "one_success"
                if spec["skip_failures"]
                else "none_failed_min_one_success"
            )
            or batch_link is None
            or not _binds_structured(batch_link, name, node)
            or (
                (require_complete_batch or uses_new_options)
                and batch_link.path is not MISSING
            )
            or (uses_new_options and batch_link.optional is True)
        ):
            raise InvalidTransform("Preserve the mapped collection policy.")
        collectors.add(owner)
        for index in range(count):
            field = f"item{index}"
            path = f"{owner}__{field}"
            child = graph.nodes.get(path)
            link = collector.inputs.get(field)
            if (
                not isinstance(child, AgentNode | CommandNode)
                or child.inputs is MISSING
                or link is None
                or not _binds_structured(link, path, child)
                or link.optional is not True
                or link.path is not MISSING
                or any(
                    not _binds_structured(ref, name, node)
                    or ref.path is MISSING
                    or ref.path.split(".")[0] != field
                    for ref in child.inputs.values()
                )
            ):
                raise InvalidTransform("Bind each item to its own slot.")
            mapped[path] = owner
    if collectors != {
        name for name, node in graph.nodes.items() if is_builtin(node, "collect")
    }:
        raise InvalidTransform("Each collector needs a fan out.")
    return mapped


def mapped_controls(
    graph: Graph | Subgraph, mapped: Mapping[str, str]
) -> dict[str, tuple[str, ...]]:
    inherited: dict[str, tuple[str, ...]] = {}
    for owner in set(mapped.values()):
        control = graph.nodes[owner].depends_on
        if control is MISSING:
            continue
        batch = f"{owner}__batch"
        seen: set[str] = set()
        pending = list(control)
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            step = graph.nodes[path]
            if step.inputs is not MISSING:
                pending.extend(
                    ref.from_
                    for ref in step.inputs.values()
                    if ref.from_ is not MISSING and ref.from_ != "$params"
                )
            if step.depends_on is not MISSING:
                pending.extend(step.depends_on)
        if batch not in seen:
            inherited[batch] = (owner,)
    for name, owner in mapped.items():
        targets = (owner, f"{owner}__batch")
        aliases = tuple(t for t in targets if graph.nodes[t].depends_on is not MISSING)
        if aliases:
            inherited[name] = aliases
    return inherited


def _declared_node_count(graph: Graph | Subgraph) -> int:
    mapped = mapped_nodes(graph)
    count = len(graph.nodes) - len(mapped) - len(set(mapped.values()))
    if count > MAX_NODES or len(graph.nodes) > MAX_EXPANDED_NODES:
        raise InvalidTransform("Declare at most 32 nodes.")
    return count


def _expanded_body_count(body: Subgraph, max_attempts: int) -> int:
    return sum(
        1 if item.attempt_invariant is True else max_attempts
        for item in body.nodes.values()
    )


def dag_issue(
    graph: Graph,
    *,
    replay_skipped: frozenset[str] = frozenset(),
    recorded_routes: bool = False,
    recorded_batches: bool = False,
) -> DagIssue | None:
    definitions = {} if graph.subgraphs is MISSING else graph.subgraphs
    used: set[str] = set()
    try:
        total = _declared_node_count(graph)
    except InvalidTransform as error:
        return DagIssue(min(graph.nodes), str(error))
    expanded = len(graph.nodes)
    for name, node in graph.nodes.items():
        if not isinstance(node, SubgraphNode):
            continue
        body = definitions.get(node.config.body)
        if body is None or node.config.body in used:
            return DagIssue(name, "Declare one distinct body for each subgraph.")
        used.add(node.config.body)
        if (
            body.retry is MISSING
            or not personal_retry(body.retry)
            or body.retry.retry_on != (ErrorClass.ATTEMPT_FAILED,)
            or body.retry.max_attempts is MISSING
            or body.inputs is not MISSING
            or body.limits is not MISSING
            or body.outputs is MISSING
            or len(body.outputs) != 1
            or node.outputs is MISSING
            or node.outputs.keys() != body.outputs.keys()
        ):
            return DagIssue(
                name, "Declare one body output and retry attempt_failed up to 3 times."
            )
        try:
            total += _declared_node_count(body) * body.retry.max_attempts
        except InvalidTransform as error:
            return DagIssue(
                name, str(error), body_node=(node.config.body, min(body.nodes))
            )
        if total > MAX_NODES:
            return DagIssue(name, "Declare at most 32 nodes across all iterations.")
        port, export = next(iter(body.outputs.items()))
        producer = body.nodes.get(export.from_)
        output = node.outputs[port]
        if (
            not isinstance(producer, AgentNode | CommandNode)
            or export.type != "StructuredOutput"
            or export.output not in producer.outputs
            or producer.outputs[export.output].type != "StructuredOutput"
            or output.type != export.type
            or output.collect is not MISSING
            or output.schema_ is MISSING
            or output.schema_
            != (
                producer.config.output_schema
                if isinstance(producer, AgentNode)
                else producer.outputs[export.output].schema_
            )
        ):
            return DagIssue(
                name,
                "Export a declared structured body output with its original schema.",
            )
        issue = _scope_issue(body, graph.params)
        if issue is not None:
            return replace(issue, name=name, body_node=(node.config.body, issue.name))
        expanded += _expanded_body_count(body, body.retry.max_attempts)
        if expanded > MAX_EXPANDED_NODES and not (recorded_batches or recorded_routes):
            return DagIssue(
                name,
                f"Expand to at most {MAX_EXPANDED_NODES} node instances "
                "across all iterations.",
            )
    if used != definitions.keys() or (graph.subgraphs is not MISSING and not used):
        return DagIssue(min(graph.nodes), "Use each declared subgraph.")
    return _scope_issue(
        graph,
        graph.params,
        replay_skipped=replay_skipped,
        recorded_routes=recorded_routes,
        recorded_batches=recorded_batches or recorded_routes,
    )


def _valid_exit_branch(node: BranchNode, groups: tuple[tuple[str, ...], ...]) -> bool:
    return (
        len(groups) == 2
        and all(len(group) == 1 for group in groups)
        and groups.count((FAIL_ATTEMPT,)) == 1
        and node.inputs is not MISSING
        and len(node.inputs) == 1
        and next(iter(node.inputs.values())).path is MISSING
    )


def _scope_issue(
    graph: Graph | Subgraph,
    params: JsonObject | MISSING,
    *,
    replay_skipped: frozenset[str] = frozenset(),
    recorded_routes: bool = False,
    recorded_batches: bool = False,
) -> DagIssue | None:
    name = min(graph.nodes)
    controlled: dict[str, str] = {}
    try:
        branches = 0
        for name in sorted(graph.nodes):
            node = graph.nodes[name]
            if not isinstance(node, BranchNode):
                continue
            branches += 1
            groups = target_groups(node)
            if isinstance(graph, Subgraph):
                if not _valid_exit_branch(node, groups):
                    return DagIssue(
                        name,
                        "Branch on one complete output and include $fail_attempt.",
                    )
            elif graph.subgraphs is not MISSING:
                return DagIssue(name, "Place the branch inside the bounded body.")
            for target in chain.from_iterable(groups):
                if isinstance(graph, Subgraph) and target == FAIL_ATTEMPT:
                    continue
                if target in controlled or target not in graph.nodes:
                    raise InvalidTransform("Use distinct declared branch targets.")
                controlled[target] = name
        if isinstance(graph, Subgraph) and branches != 1:
            return DagIssue(name, "Declare one exit branch in the body.")
        edges: dict[str, set[str]] = {}
        for name in sorted(graph.nodes):
            node = graph.nodes[name]
            issue = _validate_node(
                graph, name, node, controlled, params, replay_skipped=replay_skipped
            )
            if issue is not None:
                return issue
            edges[name] = {controlled[name]} if name in controlled else set()
            if node.inputs is not MISSING:
                edges[name].update(
                    ref.from_
                    for ref in node.inputs.values()
                    if ref.from_ is not MISSING and ref.from_ != "$params"
                )
        projected: dict[str, tuple[str, ...]] = {}
        if not recorded_routes and isinstance(graph, Graph):
            projected = mapped_controls(
                graph, mapped_nodes(graph, require_complete_batch=not recorded_batches)
            )
            for path_name, aliases in projected.items():
                edges[path_name].update(controlled[t] for t in aliases)
        if cycle := cyclic_vertices(edges):
            name = min(cycle)
            inputs = graph.nodes[name].inputs
            path: tuple[str, ...] = ()
            if inputs is not MISSING and len(edges[name] & cycle) == 1:
                for port, ref in inputs.items():
                    if ref.from_ in cycle:
                        path = ("inputs", port, "from")
                        break
            return DagIssue(name, "Remove the cyclic dependency.", path, CYCLE_HINT)
        return _route_issue(
            graph, edges, controlled, projected, recorded_routes, recorded_batches
        )
    except InvalidTransform as error:
        return DagIssue(name, str(error))


def _route_issue(
    graph: Graph | Subgraph,
    edges: dict[str, set[str]],
    controlled: dict[str, str],
    projected: Mapping[str, tuple[str, ...]],
    recorded_routes: bool,
    recorded_batches: bool,
) -> DagIssue | None:
    routes: list[tuple[set[str], set[str]]] = [(set(), set())]
    data_nodes: set[str] = set()
    ancestors: dict[str, set[str]] = {}
    order = TopologicalSorter({key: sorted(value) for key, value in edges.items()})
    for name in order.static_order():
        ancestors[name] = edges[name].union(
            *(ancestors[source] for source in edges[name])
        )
        node = graph.nodes[name]
        required = {
            ref.from_
            for ref in (() if node.inputs is MISSING else node.inputs.values())
            if ref.from_ is not MISSING
            and ref.from_ != "$params"
            and ref.optional is not True
        }
        if not recorded_routes and is_builtin(node, "collect"):
            required.add(f"{name}__batch")
        if (
            isinstance(node, CommandNode)
            and node.config.cmd == FEEDBACK_COMMAND
            and node.inputs is not MISSING
            and "left" in node.inputs
            and any(required & ancestors[producer] for producer in required)
        ):
            return DagIssue(name, "Compare two independent agent summaries.")
        choices = target_groups(node) if isinstance(node, BranchNode) else ()
        if not choices:
            data_nodes.add(name)
        reachable = False
        expanded: list[tuple[set[str], set[str]]] = []
        for completed, selected in routes:
            if (
                (name in controlled and name not in selected)
                or any(alias not in selected for alias in projected.get(name, ()))
                or not required <= completed
                or (edges[name] and edges[name].isdisjoint(completed))
            ):
                expanded.append((completed, selected))
                continue
            reachable = True
            completed.add(name)
            if choices:
                expanded.extend(
                    (completed.copy(), selected.union(group)) for group in choices
                )
            else:
                expanded.append((completed, selected))
        if not reachable:
            return DagIssue(
                name, "Mandatory inputs cannot succeed together on any branch route."
            )
        routes = expanded
    if isinstance(graph, Subgraph):
        if graph.outputs is MISSING:
            raise InvalidTransform("Declare the exit output.")
        exit_node = next(iter(graph.outputs.values())).from_
        for completed, selected in routes:
            if FAIL_ATTEMPT in selected:
                continue
            if exit_node not in completed or ancestors[exit_node] != set(
                graph.nodes
            ) - {exit_node}:
                return DagIssue(
                    exit_node, "Return the terminal output of the successful branch."
                )
        branch = next(
            name for name, node in graph.nodes.items() if isinstance(node, BranchNode)
        )
        if any(
            node.attempt_invariant is True and name not in ancestors[branch]
            for name, node in graph.nodes.items()
        ):
            return DagIssue(branch, "Complete invariant steps before branching.")
    guaranteed = set(graph.nodes)
    for completed, selected in routes:
        if FAIL_ATTEMPT in selected:
            continue
        guaranteed.intersection_update(completed)
        sinks = completed & data_nodes
        for name in completed:
            sinks.difference_update(edges[name])
        if not sinks:
            return DagIssue(
                min(completed), "Every branch route needs a completed data sink."
            )
    for name in sorted(graph.nodes):
        inputs = graph.nodes[name].inputs
        if inputs is MISSING:
            continue
        is_collector = is_builtin(graph.nodes[name], "collect")
        if recorded_batches and is_collector:
            continue
        checked = (inputs["batch"],) if is_collector else inputs.values()
        if any(ref.optional is True and ref.from_ in guaranteed for ref in checked):
            return DagIssue(
                name, "Use optional only for branch alternatives at a join."
            )
    return None


def supported_dag(
    graph: Graph,
    *,
    replay_skipped: frozenset[str] = frozenset(),
    recorded_routes: bool = False,
    recorded_batches: bool = False,
) -> bool:
    return (
        general_graph(graph)
        and dag_issue(
            graph,
            replay_skipped=replay_skipped,
            recorded_routes=recorded_routes,
            recorded_batches=recorded_batches,
        )
        is None
    )


def personal_node(graph: Graph, path: str) -> Node | None:
    wrapper, marker, suffix = path.partition("@")
    if not marker:
        return graph.nodes.get(path)
    owner = graph.nodes.get(wrapper)
    number, _, local = suffix.partition(".")
    if not isinstance(owner, SubgraphNode) or graph.subgraphs is MISSING:
        return None
    body = graph.subgraphs.get(owner.config.body)
    if (
        body is None
        or body.retry is MISSING
        or body.retry.max_attempts is MISSING
        or number not in ("1", "2", "3")
        or int(number) > body.retry.max_attempts
    ):
        return None
    node = body.nodes.get(local)
    if node is None or (node.attempt_invariant is True and number != "1"):
        return None
    return node
