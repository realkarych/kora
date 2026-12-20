import ast
import tokenize
from collections.abc import Mapping
from dataclasses import dataclass
from io import StringIO
from typing import TypeGuard, cast

from pydantic import TypeAdapter, ValidationError

from kora.dsl.pydantic_schema import (
    SUPPORTED_PYDANTIC_IMPORTS,
    SUPPORTED_TYPING_IMPORTS,
    ModelSpec,
    lower_ast_model,
    parse_model_classes,
)
from kora.dsl.source import SourceRefusal
from kora.ir.contracts import SCHEMA_DIALECT, permits_parameter_object
from kora.ir.feedback import (
    FEEDBACK_COMMAND,
    REPORT_FILE,
    ReportBranch,
    ReportMode,
    ReportTarget,
)
from kora.ir.inbox import InboxStep
from kora.ir.json import JsonObject, JsonShapeError, JsonValue, parse_json_object
from kora.ir.scalars import Duration, Expression, HarnessName, NodeId
from kora.ir.text import PLACEHOLDERS, utf8_length

MAX_TOKENS = 256
MAX_NESTING = 16
OPENERS = {"(": ")", "[": "]", "{": "}"}
CLOSERS = frozenset(OPENERS.values())
RESERVED_NAMES = frozenset({"approval", "graph", "node", "__debug__"})
CHANGE_OPERAND = "{input_root}/change.json"
NODE_ID: TypeAdapter[NodeId] = TypeAdapter(NodeId)
HARNESS_NAME: TypeAdapter[HarnessName] = TypeAdapter(HarnessName)
EXPRESSION: TypeAdapter[Expression] = TypeAdapter(Expression)
DURATION: TypeAdapter[Duration] = TypeAdapter(Duration)


@dataclass(frozen=True, slots=True)
class Agent:
    name: str
    harness: str
    prompt: str
    line: int


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    arguments: tuple[str, ...]
    line: int


@dataclass(frozen=True, slots=True)
class Approval:
    name: str
    timeout: str
    input_name: str
    line: int


@dataclass(frozen=True, slots=True)
class GraphSyntax:
    name: str
    namespace: str
    repo: str
    rev: str
    agent: Agent
    command: Command
    approval: Approval
    line: int
    commit_reference: bool


@dataclass(frozen=True, slots=True)
class Report:
    binding: str
    mode: ReportMode
    name: str
    line: int


@dataclass(frozen=True, slots=True)
class ParameterAgent:
    binding: str
    agent: Agent
    output_schema: JsonObject


@dataclass(frozen=True, slots=True)
class ParameterGraph:
    name: str
    namespace: str
    agents: tuple[ParameterAgent, ...]
    params: JsonObject
    line: int
    reports: tuple[Report, ...]
    branch: ReportBranch | None
    last_line: int
    join: ReportTarget | None
    review: InboxStep | None


def preflight(source: str) -> None:
    closing: list[str] = []
    count = 0
    try:
        for token in tokenize.generate_tokens(StringIO(source).readline):
            kind, spelling = token.type, token.string
            line = token.start[0]
            if kind in (tokenize.COMMENT, tokenize.NL, tokenize.ENDMARKER):
                continue
            count += 1
            if count > MAX_TOKENS:
                raise SourceRefusal("Python source exceeds the 256-token limit.", line)
            if kind == tokenize.STRING:
                if not spelling.startswith(("'", '"')) or "\\" in spelling:
                    raise SourceRefusal(
                        "Use unprefixed Python strings without escapes.", line
                    )
            elif kind == tokenize.OP:
                if spelling in OPENERS:
                    closing.append(OPENERS[spelling])
                    if len(closing) > MAX_NESTING:
                        raise SourceRefusal(
                            "Python source exceeds the delimiter nesting limit of 16.",
                            line,
                        )
                elif spelling in CLOSERS and (not closing or closing.pop() != spelling):
                    raise SourceRefusal(
                        "Python source must have balanced delimiters.", line
                    )
            elif kind not in (
                tokenize.NAME,
                tokenize.NUMBER,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
            ):
                raise SourceRefusal(
                    "Python source contains an unsupported token.", line
                )
    except tokenize.TokenError as error:
        line, _ = cast("tuple[int, int]", error.args[1])
        raise SourceRefusal(
            "Python source does not tokenize as supported syntax.", line
        ) from None
    except SyntaxError as error:
        raise SourceRefusal(
            "Python source does not tokenize as supported syntax.", error.lineno
        ) from None
    if closing:
        raise SourceRefusal("Python source must have balanced delimiters.")


def is_name(value: ast.expr | None, spelling: str) -> bool:
    return isinstance(value, ast.Name) and value.id == spelling


def literal(
    value: ast.expr | None, line: int, *, allow_change_operand: bool = False
) -> str:
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        raise SourceRefusal(
            "Use a literal Python string for this value.",
            value.lineno if value is not None else line,
        )
    text = value.value
    if "\x00" in text or utf8_length(text) is None:
        raise SourceRefusal("A literal contains invalid IR text.", value.lineno)
    if allow_change_operand and text == CHANGE_OPERAND:
        return text
    if any(marker in text for marker in PLACEHOLDERS):
        raise SourceRefusal(
            "Templates and command placeholders are unavailable in this mode.",
            value.lineno,
        )
    return text


def ir_value(value: str, adapter: TypeAdapter[str], line: int) -> str:
    try:
        return adapter.validate_python(value)
    except ValidationError:
        raise SourceRefusal(
            "A declared value does not satisfy its IR field constraints.", line
        ) from None


def ir_literal(value: ast.expr, adapter: TypeAdapter[str]) -> str:
    return ir_value(literal(value, value.lineno), adapter, value.lineno)


def fields(
    call: ast.Call,
    required: set[str],
    unknown_code: str = "DSL011",
    *,
    missing_code: str = "DSL016",
    optional: tuple[str, ...] = (),
) -> dict[str, ast.expr]:
    result: dict[str, ast.expr] = {}
    for keyword in call.keywords:
        name = keyword.arg
        if name is None or name in result:
            raise SourceRefusal("Use each explicit keyword once.", keyword.lineno)
        if name not in required and name not in optional:
            raise SourceRefusal(
                "This declaration has an unsupported keyword.",
                keyword.lineno,
                unknown_code,
            )
        result[name] = keyword.value
    if not required <= result.keys():
        raise SourceRefusal(
            "This declaration is missing a required keyword.", call.lineno, missing_code
        )
    return result


def assignment(
    statement: ast.stmt, reserved_names: frozenset[str]
) -> tuple[str, ast.Call]:
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target = statement.targets[0]
        call = statement.value
        if (
            isinstance(target, ast.Name)
            and target.id not in reserved_names
            and isinstance(call, ast.Call)
        ):
            return target.id, call
    raise SourceRefusal(
        "Declare the agent and command with distinct local assignments.",
        statement.lineno,
    )


def is_node_call(value: ast.expr, kind: str) -> TypeGuard[ast.Call]:
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and is_name(value.func.value, "node")
        and value.func.attr == kind
        and len(value.args) == 1
    )


def node_call(
    value: ast.Call, kind: str, line: int, *, require_inputs: bool = False
) -> ast.Call:
    if require_inputs and is_node_call(value, kind):
        raise SourceRefusal("Bind the declared command input.", line, "DSL003")
    constructor = value.func if require_inputs else value
    if is_node_call(constructor, kind):
        return constructor
    raise SourceRefusal(
        "Declare the agent and command with distinct local assignments.", line
    )


def declares_output(output: ast.expr, name: str, type_name: str) -> bool:
    return (
        isinstance(output, ast.Dict)
        and len(output.keys) == 1
        and literal(output.keys[0], output.lineno) == name
        and is_name(output.values[0], type_name)
    )


def agent(
    call: ast.Call, config: dict[str, ast.expr], *, commit_reference: bool
) -> Agent:
    output = config["output"]
    output_name = "change" if commit_reference else "summary"
    output_type = "VcsRef" if commit_reference else "StructuredOutput"
    if not declares_output(output, output_name, output_type):
        if commit_reference:
            raise SourceRefusal(
                "Declare the agent change as VcsRef.", output.lineno, "DSL003"
            )
        raise SourceRefusal(
            "Declare the agent summary as StructuredOutput.", output.lineno
        )
    if commit_reference:
        fixed_value(config["harness"], "claude")
        trust = config["trust_repo_config"]
        if not isinstance(trust, ast.Constant) or trust.value is not False:
            raise SourceRefusal("Set trust_repo_config to False.", trust.lineno)
    return Agent(
        ir_literal(call.args[0], NODE_ID),
        ir_literal(config["harness"], HARNESS_NAME),
        literal(config["prompt"], call.lineno),
        call.lineno,
    )


def schema_literal(value: ast.expr) -> JsonValue:
    if isinstance(value, ast.Dict):
        result: JsonObject = {}
        for key, item in zip(value.keys, value.values, strict=True):
            name = literal(key, value.lineno)
            if name in result:
                raise SourceRefusal("Use each schema key once.", item.lineno)
            result[name] = schema_literal(item)
        return result
    if isinstance(value, ast.List):
        return [schema_literal(item) for item in value.elts]
    if isinstance(value, ast.Constant):
        scalar: object = value.value
        if scalar is None or isinstance(scalar, bool | int | float):
            return scalar
    if (
        isinstance(value, ast.UnaryOp)
        and isinstance(value.op, ast.USub)
        and isinstance(value.operand, ast.Constant)
    ):
        number: object = value.operand.value
        if type(number) is int or type(number) is float:
            return -number
    return literal(value, value.lineno)


def literal_schema(schema: ast.expr) -> JsonObject:
    try:
        return parse_json_object(schema_literal(schema))
    except JsonShapeError:
        raise SourceRefusal(
            "Declare a literal JSON schema object.", schema.lineno
        ) from None


def schema_argument(
    schema: ast.expr, models: Mapping[str, ModelSpec], *, include_dialect: bool
) -> JsonObject:
    if isinstance(schema, ast.Name):
        if schema.id in models:
            return lower_ast_model(
                schema.id, models, line=schema.lineno, include_dialect=include_dialect
            )
        raise SourceRefusal(
            "Declare a literal JSON schema object or BaseModel subclass.", schema.lineno
        )
    if (
        isinstance(schema, ast.Call)
        and isinstance(schema.func, ast.Name)
        and schema.func.id in models
    ):
        raise SourceRefusal(
            "Pass a BaseModel subclass, not an instance.", schema.lineno
        )
    result = literal_schema(schema)
    if include_dialect:
        result.setdefault("$schema", SCHEMA_DIALECT)
    return result


def report_call(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    producers: tuple[ParameterAgent, ...],
) -> tuple[str, str, ast.expr]:
    target, source = assignment(
        statement, reserved_names | {item.binding for item in producers}
    )
    call = node_call(source, "command", statement.lineno)
    name = ir_literal(call.args[0], NODE_ID)
    if any(name == item.agent.name for item in producers):
        raise SourceRefusal("Node IDs must be distinct.", call.lineno, "DSL002")
    config = fields(call, {"cmd", "inputs", "output", "output_file"})
    cmd = config["cmd"]
    if (
        not isinstance(cmd, ast.List)
        or tuple(literal(item, item.lineno) for item in cmd.elts) != FEEDBACK_COMMAND
    ):
        raise SourceRefusal("Use the installed feedback report command.", cmd.lineno)
    fixed_value(config["output_file"], REPORT_FILE)
    output = config["output"]
    if not declares_output(output, "report", "StructuredOutput"):
        raise SourceRefusal("Declare the report as StructuredOutput.", output.lineno)
    return target, name, config["inputs"]


def joined_report(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    producers: tuple[ParameterAgent, ...],
) -> ReportTarget:
    _, name, inputs = report_call(statement, reserved_names, producers)
    if isinstance(inputs, ast.Dict) and len(inputs.keys) == 3:
        refs = {
            literal(key, inputs.lineno): item
            for key, item in zip(inputs.keys, inputs.values, strict=True)
        }
        agents = {item.binding: item.agent.name for item in producers}
        if (
            refs.keys() == {"data", "left", "right"}
            and literal(refs["data"], inputs.lineno) == "$params"
        ):
            paths = {
                key: agents[value.value.id]
                for key, value in refs.items()
                if isinstance(value, ast.Attribute)
                and value.attr == "summary"
                and isinstance(value.value, ast.Name)
                and value.value.id in agents
            }
            if len(set(paths.values())) == 2:
                return ReportTarget(name, tuple(paths.items()))
    raise SourceRefusal(
        "Bind data to $params and left and right to distinct agent summaries.",
        inputs.lineno,
        "DSL003",
    )


def feedback_report(
    statement: ast.stmt, reserved_names: frozenset[str], producer: ParameterAgent
) -> Report:
    target, name, inputs = report_call(statement, reserved_names, (producer,))
    if isinstance(inputs, ast.Dict) and len(inputs.keys) == 2:
        refs = {
            literal(key, inputs.lineno): item
            for key, item in zip(inputs.keys, inputs.values, strict=True)
        }
        mode = next((mode for mode in ReportMode if mode.value in refs), None)
        if mode is None:
            raise SourceRefusal("Name the report input.", inputs.lineno, "DSL003")
        summary = refs.get(mode.value)
        if (
            "data" in refs
            and literal(refs["data"], inputs.lineno) == "$params"
            and isinstance(summary, ast.Attribute)
            and is_name(summary.value, producer.binding)
            and summary.attr == "summary"
        ):
            return Report(target, mode, name, statement.lineno)
    raise SourceRefusal(
        "Bind data to $params and the report input to the agent summary.",
        inputs.lineno,
        "DSL003",
    )


def branch_statement(
    statement: ast.stmt, reports: tuple[Report, ...], binding: str, producer: Agent
) -> ReportBranch:
    if not (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Call)
        and is_name(statement.value.func.func, "branch")
        and len(statement.value.func.args) == 2
        and len(statement.value.keywords) == 1
    ):
        raise SourceRefusal(
            "Declare a branch with one named input.", statement.lineno, "DSL003"
        )
    bound = statement.value
    call = statement.value.func
    targets = fields(call, {"then", "else_"})
    name = ir_literal(call.args[0], NODE_ID)
    if name in {producer.name, *(report.name for report in reports)}:
        raise SourceRefusal("Node IDs must be distinct.", call.lineno, "DSL002")
    key = bound.keywords[0].arg
    if key is None:
        raise SourceRefusal("Name the branch input.", bound.lineno, "DSL003")
    value = bound_fields(bound, {key})[key]
    if not (
        isinstance(value, ast.Attribute)
        and is_name(value.value, binding)
        and value.attr == "summary"
    ):
        raise SourceRefusal(
            "Bind the branch to the agent summary.", value.lineno, "DSL003"
        )
    paths = {report.binding: report.name for report in reports}
    then, otherwise = targets["then"], targets["else_"]
    if not (
        isinstance(then, ast.Name)
        and isinstance(otherwise, ast.Name)
        and {then.id, otherwise.id} == set(paths)
    ):
        raise SourceRefusal(
            "Choose between the two declared commands.", call.lineno, "DSL003"
        )
    return ReportBranch(
        producer.name,
        name,
        ir_value(key, NODE_ID, bound.lineno),
        ir_literal(call.args[1], EXPRESSION),
        paths[then.id],
        paths[otherwise.id],
    )


def parameter_agent(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
) -> ParameterAgent:
    binding, source = assignment(statement, reserved_names)
    call = node_call(source, "agent", source.lineno)
    config = fields(call, {"harness", "prompt", "inputs", "output", "output_schema"})
    fixed_value(config["harness"], "codex")
    inputs = config["inputs"]
    if not (
        isinstance(inputs, ast.Dict)
        and len(inputs.keys) == 1
        and literal(inputs.keys[0], inputs.lineno) == "data"
        and literal(inputs.values[0], inputs.lineno) == "$params"
    ):
        raise SourceRefusal("Bind data to $params.", inputs.lineno, "DSL003")
    output_schema = schema_argument(
        config["output_schema"], models, include_dialect=True
    )
    return ParameterAgent(
        binding, agent(call, config, commit_reference=False), output_schema
    )


def parameter_graph(
    function: ast.FunctionDef,
    decorator: ast.Call,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
) -> ParameterGraph:
    graph = fields(decorator, {"namespace", "runtime"}, "DSL016", optional=("params",))
    fixed_value(graph["runtime"], "local")
    params: JsonObject = (
        schema_argument(graph["params"], models, include_dialect=False)
        if "params" in graph
        else {"type": "object"}
    )
    if not permits_parameter_object(params):
        raise SourceRefusal(
            "The parameter schema must allow an object.", graph["params"].lineno
        )
    initial = parameter_agent(function.body[0], reserved_names, models)
    binding, producer = initial.binding, initial.agent
    agents: tuple[ParameterAgent, ...] = (initial,)
    join = None
    reports: tuple[Report, ...] = ()
    branch = None
    review = None
    last = function.body[-1]
    if (
        len(function.body) == 2
        and isinstance(last, ast.Expr)
        and is_node_call(last.value, "human_input")
    ):
        step = last.value
        args = fields(step, {"result", "question"})
        name = ir_literal(step.args[0], NODE_ID)
        question = literal(args["question"], step.lineno)
        if (
            name == producer.name
            or not is_name(args["result"], binding)
            or not question.strip()
            or len(question) > 512
            or not question.isprintable()
        ):
            raise SourceRefusal(
                "Use a distinct review step and a short question.",
                step.lineno,
            )
        review = InboxStep(producer.name, name, question)
    elif len(function.body) == 3:
        sibling = parameter_agent(function.body[1], reserved_names | {binding}, models)
        if sibling.agent.name == producer.name:
            raise SourceRefusal(
                "Node IDs must be distinct.", sibling.agent.line, "DSL002"
            )
        agents = (initial, sibling)
        join = joined_report(last, reserved_names, agents)
    elif len(function.body) >= 2:
        first = feedback_report(function.body[1], reserved_names, initial)
        reports = (first,)
        if len(function.body) == 4:
            second = feedback_report(
                function.body[2], reserved_names | {first.binding}, initial
            )
            if second.name == first.name:
                raise SourceRefusal("Node IDs must be distinct.", second.line, "DSL002")
            reports = (*reports, second)
            branch = branch_statement(function.body[3], reports, binding, producer)
    return ParameterGraph(
        ir_value(function.name, NODE_ID, function.lineno),
        ir_literal(graph["namespace"], NODE_ID),
        agents,
        params,
        function.lineno,
        reports,
        branch,
        last.lineno,
        join,
        review,
    )


def command(call: ast.Call, binding: ast.Call | None, agent_binding: str) -> Command:
    if binding is None:
        arguments = fields(call, {"cmd"})["cmd"]
    else:
        inputs = bound_fields(binding, {"change"})
        require_change_reference(inputs["change"], agent_binding)
        config = fields(call, {"cmd", "workspace"}, missing_code="DSL003")
        require_change_reference(config["workspace"], agent_binding)
        arguments = config["cmd"]
    if not isinstance(arguments, ast.List) or not arguments.elts:
        raise SourceRefusal(
            "Declare a nonempty list of command argument strings.", arguments.lineno
        )
    return Command(
        ir_literal(call.args[0], NODE_ID),
        tuple(
            literal(
                item,
                call.lineno,
                allow_change_operand=binding is not None and index > 0,
            )
            for index, item in enumerate(arguments.elts)
        ),
        call.lineno,
    )


def bound_fields(call: ast.Call, required: set[str]) -> dict[str, ast.expr]:
    if call.args:
        raise SourceRefusal("Bind inputs by keyword.", call.lineno, "DSL003")
    return fields(call, required, "DSL003", missing_code="DSL003")


def require_change_reference(value: ast.expr, agent_binding: str) -> None:
    if not (
        isinstance(value, ast.Attribute)
        and is_name(value.value, agent_binding)
        and value.attr == "change"
    ):
        raise SourceRefusal(
            "Use the declared agent's whole change output.", value.lineno, "DSL003"
        )


def control_edge(statement: ast.stmt, first: str, second: str) -> None:
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.BinOp):
        edge = statement.value
        if isinstance(edge.op, ast.RShift):
            if is_name(edge.left, first) and is_name(edge.right, second):
                return
            raise SourceRefusal(
                "Connect the agent and command through their declared local bindings.",
                statement.lineno,
                "DSL003",
            )
    raise SourceRefusal(
        "Declare one agent-to-command control edge using >>.", statement.lineno
    )


def approval(
    statement: ast.stmt, command_binding: str, agent_binding: str | None
) -> Approval:
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
        raise SourceRefusal(
            "Declare a CLI approval with a direct command input.", statement.lineno
        )
    bind = statement.value
    if (
        agent_binding is not None
        and is_name(bind.func, "approval")
        and len(bind.args) == 1
    ):
        raise SourceRefusal(
            "Bind the approval change and gate by keyword.", bind.lineno, "DSL003"
        )
    call = bind.func
    if (
        not isinstance(call, ast.Call)
        or not is_name(call.func, "approval")
        or len(call.args) != 1
    ):
        raise SourceRefusal(
            "Declare a CLI approval with a direct command input.", statement.lineno
        )
    if agent_binding is not None:
        return bound_approval(call, bind, agent_binding, command_binding)
    if bind.args or len(bind.keywords) != 1:
        raise SourceRefusal(
            "Bind one approval input to the command by keyword.", bind.lineno, "DSL003"
        )
    binding = bind.keywords[0]
    if binding.arg is None or not is_name(binding.value, command_binding):
        raise SourceRefusal(
            "Bind the approval input to the declared command.", binding.lineno, "DSL003"
        )
    config = fields(call, {"channel", "timeout", "on_expiry"})
    fixed_value(config["channel"], "cli")
    fixed_value(config["on_expiry"], "fail")
    return Approval(
        ir_literal(call.args[0], NODE_ID),
        ir_literal(config["timeout"], DURATION),
        ir_value(binding.arg, NODE_ID, binding.lineno),
        call.lineno,
    )


def bound_approval(
    call: ast.Call, bind: ast.Call, agent_binding: str, command_binding: str
) -> Approval:
    inputs = bound_fields(bind, {"change", "gate"})
    require_change_reference(inputs["change"], agent_binding)
    if not is_name(inputs["gate"], command_binding):
        raise SourceRefusal(
            "Bind the approval gate to the declared command.",
            inputs["gate"].lineno,
            "DSL003",
        )
    config = fields(call, {"channel", "timeout", "on_expiry", "binds"})
    fixed_value(config["channel"], "cli")
    fixed_value(config["timeout"], "1h")
    fixed_value(config["on_expiry"], "fail")
    approval_binds(config["binds"])
    return Approval(ir_literal(call.args[0], NODE_ID), "1h", "gate", call.lineno)


def approval_binds(value: ast.expr) -> None:
    if isinstance(value, ast.Dict) and len(value.keys) == 2:
        bindings = {
            literal(key, value.lineno): item
            for key, item in zip(value.keys, value.values, strict=True)
        }
        vcs_ref = bindings.get("vcs_ref")
        gates = bindings.get("gate_digests")
        if (
            vcs_ref is not None
            and literal(vcs_ref, vcs_ref.lineno) == "inputs.change"
            and isinstance(gates, ast.List)
            and len(gates.elts) == 1
            and literal(gates.elts[0], gates.lineno) == "inputs.gate"
        ):
            return
    raise SourceRefusal(
        "Bind the approval to its declared change and gate inputs.",
        value.lineno,
        "DSL003",
    )


def fixed_value(value: ast.expr, expected: str) -> None:
    if literal(value, value.lineno) != expected:
        raise SourceRefusal(
            "This declaration requires the fixed early-mode value.", value.lineno
        )


def graph_function(
    module: ast.Module,
) -> tuple[ast.FunctionDef, bool, bool, dict[str, ModelSpec], frozenset[str]]:
    import_statements: list[ast.ImportFrom] = []
    index = 0
    while index < len(module.body) and isinstance(module.body[index], ast.ImportFrom):
        import_statements.append(cast("ast.ImportFrom", module.body[index]))
        index += 1
    body_statements = module.body[index:]
    if not import_statements:
        raise SourceRefusal(
            "Use only the supported unaliased Python DSL imports.",
            module.body[0].lineno if module.body else None,
        )
    if not body_statements:
        raise SourceRefusal("Declare one graph function after the imports.")
    trailing = body_statements[-1]
    branching = (
        isinstance(trailing, ast.FunctionDef)
        and len(trailing.body) == 4
        and any(
            item.module == "kora"
            and any(alias.name == "branch" for alias in item.names)
            for item in import_statements
        )
    )
    parameterized = isinstance(trailing, ast.FunctionDef) and len(trailing.body) in (
        1,
        2,
        3,
    )
    required = {
        "kora": {"graph", "node"} if parameterized else {"approval", "graph", "node"},
        "kora.artifacts": {"StructuredOutput"},
    }
    if branching:
        required["kora"] = {"branch", "graph", "node"}
    optional_modules: dict[str, frozenset[str]] = {
        "pydantic": SUPPORTED_PYDANTIC_IMPORTS,
        "typing": SUPPORTED_TYPING_IMPORTS,
    }
    commit_reference = False
    pydantic_names: set[str] = set()
    typing_names: set[str] = set()
    for statement in import_statements:
        if statement.level != 0 or any(
            alias.asname is not None for alias in statement.names
        ):
            raise SourceRefusal(
                "Use only the supported unaliased Python DSL imports.",
                statement.lineno,
            )
        module_name = statement.module or ""
        imported = {alias.name for alias in statement.names}
        if module_name in required:
            names = required.pop(module_name)
            if len(statement.names) == len(names) and (
                imported == names
                or (
                    not parameterized
                    and not branching
                    and module_name == "kora.artifacts"
                    and imported == {"VcsRef"}
                )
            ):
                if imported == {"VcsRef"}:
                    commit_reference = True
                continue
        elif module_name in optional_modules:
            allowed_names = optional_modules.pop(module_name)
            if (
                imported
                and len(statement.names) == len(imported)
                and imported <= allowed_names
            ):
                if module_name == "pydantic":
                    pydantic_names.update(imported)
                else:
                    typing_names.update(imported)
                continue
        raise SourceRefusal(
            "Use only the supported unaliased Python DSL imports.", statement.lineno
        )
    if required:
        raise SourceRefusal("Declare one graph function after the imports.")
    if not isinstance(trailing, ast.FunctionDef):
        raise SourceRefusal("Declare one synchronous graph function.", trailing.lineno)
    model_statements = body_statements[:-1]
    if model_statements and not pydantic_names and not typing_names:
        if isinstance(model_statements[0], ast.ClassDef):
            raise SourceRefusal(
                "Import BaseModel from pydantic before declaring models.",
                model_statements[0].lineno,
            )
        raise SourceRefusal(
            "Declare exactly one graph function after the imports.",
            model_statements[0].lineno,
        )
    extra_reserved = frozenset(pydantic_names | typing_names)
    branch_names: frozenset[str] = frozenset({"branch"}) if branching else frozenset()
    reserved_names: frozenset[str] = (
        RESERVED_NAMES
        | {"VcsRef" if commit_reference else "StructuredOutput"}
        | branch_names
        | extra_reserved
    )
    models = parse_model_classes(
        model_statements,
        reserved_names=reserved_names,
        pydantic_names=frozenset(pydantic_names),
        typing_names=frozenset(typing_names),
    )
    return trailing, commit_reference, branching, models, extra_reserved


def graph_syntax(source: str) -> GraphSyntax | ParameterGraph:
    preflight(source)
    try:
        module = ast.parse(source, filename="<graph-source>")
    except SyntaxError as error:
        raise SourceRefusal("Python source has invalid syntax.", error.lineno) from None
    except RecursionError:
        raise SourceRefusal(
            "Python source exceeds the parser's structural limit."
        ) from None
    function, commit_reference, branching, models, extra_reserved = graph_function(
        module
    )
    reserved_names = (
        RESERVED_NAMES
        | {"VcsRef" if commit_reference else "StructuredOutput"}
        | extra_reserved
        | frozenset(models)
    )
    if branching:
        reserved_names = reserved_names | {"branch"}
    args = function.args
    type_params: object = getattr(function, "type_params", ())
    if (
        function.name in reserved_names
        or type_params
        or args.posonlyargs
        or args.args
        or args.kwonlyargs
        or args.vararg
        or args.kwarg
        or (
            function.returns is not None
            and not (
                isinstance(function.returns, ast.Constant)
                and function.returns.value is None
            )
        )
        or len(function.decorator_list) != 1
    ):
        raise SourceRefusal(
            "Declare a parameterless graph function with one graph decorator.",
            function.lineno,
        )
    decorator = function.decorator_list[0]
    if (
        not isinstance(decorator, ast.Call)
        or not is_name(decorator.func, "graph")
        or decorator.args
    ):
        raise SourceRefusal(
            "Use the graph decorator with explicit keyword arguments.", decorator.lineno
        )
    if branching or len(function.body) in (1, 2, 3):
        return parameter_graph(function, decorator, reserved_names, models)
    config = fields(decorator, {"namespace", "repo", "rev", "runtime", "vcs"}, "DSL016")
    fixed_value(config["runtime"], "local")
    fixed_value(config["vcs"], "git")
    if len(function.body) < 4:
        raise SourceRefusal(
            "Declare exactly the agent, command, edge and approval statements.",
            function.lineno,
        )
    first, second, edge, last = function.body[:4]
    agent_binding, agent_source = assignment(first, reserved_names)
    agent_call = node_call(agent_source, "agent", first.lineno)
    command_binding, command_source = assignment(second, reserved_names)
    command_input = command_source if commit_reference else None
    command_call = node_call(
        command_source, "command", second.lineno, require_inputs=commit_reference
    )
    if agent_binding == command_binding:
        raise SourceRefusal(
            "Use distinct local bindings for the agent and command.", second.lineno
        )
    required = {"harness", "prompt", "output"}
    if commit_reference:
        required.add("trust_repo_config")
    agent_node = agent(
        agent_call, fields(agent_call, required), commit_reference=commit_reference
    )
    command_node = command(command_call, command_input, agent_binding)
    control_edge(edge, agent_binding, command_binding)
    approval_node = approval(
        last, command_binding, agent_binding if commit_reference else None
    )
    if len(function.body) > 4:
        raise SourceRefusal(
            "The graph body has an unsupported extra statement.",
            function.body[4].lineno,
        )
    if agent_node.name == command_node.name:
        raise SourceRefusal(
            "Node IDs must be distinct.", command_call.args[0].lineno, "DSL002"
        )
    if approval_node.name in (agent_node.name, command_node.name):
        raise SourceRefusal("Node IDs must be distinct.", approval_node.line, "DSL002")
    return GraphSyntax(
        ir_value(function.name, NODE_ID, function.lineno),
        ir_literal(config["namespace"], NODE_ID),
        literal(config["repo"], decorator.lineno),
        literal(config["rev"], decorator.lineno),
        agent_node,
        command_node,
        approval_node,
        function.lineno,
        commit_reference,
    )
