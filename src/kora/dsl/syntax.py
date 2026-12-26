import ast
import tokenize
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from io import StringIO
from itertools import chain, pairwise
from typing import Literal, TypeGuard, cast

from pydantic import TypeAdapter, ValidationError

from kora.dsl.pydantic_schema import (
    SUPPORTED_PYDANTIC_IMPORTS,
    SUPPORTED_TYPING_IMPORTS,
    ModelSpec,
    lower_ast_model,
    parse_model_classes,
)
from kora.dsl.source import SOURCE_LABEL, SourceRefusal
from kora.ir.checked_review import ANSWER_SCHEMA, QUOTE, RULE, SOURCE, valid_params
from kora.ir.contracts import SCHEMA_DIALECT, permits_parameter_object
from kora.ir.feedback import (
    FEEDBACK_COMMAND,
    FEEDBACK_RETRY_HINT,
    FEEDBACK_RETRY_REFUSAL,
    REPORT_FILE,
    ReportBranch,
    ReportMode,
    ReportTarget,
    feedback_config,
)
from kora.ir.inbox import InboxStep
from kora.ir.json import JsonObject, JsonShapeError, JsonValue, parse_json_object
from kora.ir.personal_dag import (
    DEFAULT_RETRY,
    MAX_ATTEMPTS,
    MAX_NODES,
    PROJECT_PATH,
    RETRYABLE,
    RULES,
    SELECTION_HINT,
    InvalidProjectField,
    builtin_config,
    check_operation_types,
    project_hint,
    projected_schema,
    target_groups,
)
from kora.ir.scalars import Duration, Expression, HarnessName, NodeId
from kora.ir.structured_output import same_descriptor
from kora.ir.text import PLACEHOLDERS, utf8_length
from kora.ir.topology import BranchNode
from kora.ir.transforms import InvalidTransform, path_text

MAX_TOKENS = 1024
PREFLIGHT_LIMIT_HINT = (
    f"Keep the whole file within {MAX_TOKENS:,} tokens. Replace verbose JSON Schema "
    "dicts in params and output_schema with Pydantic "
    "BaseModel subclasses. Punctuation and literals count as tokens. Comments "
    "and blank lines do not."
)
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
    draft: str | None = None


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
    checked: bool = False


@dataclass(frozen=True, slots=True)
class CandidateAgent:
    binding: str
    agent: Agent
    output_schema: JsonObject | None
    uses_params: bool


@dataclass(frozen=True, slots=True)
class CandidateBenchmark:
    binding: str
    name: str
    arguments: tuple[str, ...]
    candidate_name: str
    output_file: str
    line: int


@dataclass(frozen=True, slots=True)
class CandidateSelector:
    binding: str
    name: str
    arguments: tuple[str, ...]
    inputs: tuple[tuple[str, str, str, str], ...]
    output_file: str
    line: int


@dataclass(frozen=True, slots=True)
class CandidateApproval:
    name: str
    timeout: str
    inputs: tuple[tuple[str, str, str, str], ...]
    vcs_ref: str
    gate_digests: tuple[str, ...]
    line: int


@dataclass(frozen=True, slots=True)
class CandidateGraph:
    name: str
    namespace: str
    repo: str
    rev: str
    params: JsonObject
    candidates: tuple[CandidateAgent, ...]
    benchmarks: tuple[CandidateBenchmark, ...]
    selector: CandidateSelector
    approval: CandidateApproval
    line: int


def preflight(source: str) -> None:
    closing: list[str] = []
    count = 0
    excess_line: int | None = None
    recent: deque[str] = deque(maxlen=4)
    uses_model = False
    try:
        for token in tokenize.generate_tokens(StringIO(source).readline):
            kind, spelling = token.type, token.string
            line = token.start[0]
            if kind in (tokenize.COMMENT, tokenize.NL, tokenize.ENDMARKER):
                continue
            count += 1
            recent.append(spelling)
            if (
                len(recent) == 4
                and recent[0] == "class"
                and recent[2] == "("
                and spelling == "BaseModel"
            ):
                uses_model = True
            if count > MAX_TOKENS:
                excess_line = excess_line or line
                continue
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
    if excess_line is not None:
        hint = (
            "Trim unused BaseModel fields and move long prose out of the schema."
            if uses_model
            else PREFLIGHT_LIMIT_HINT
        )
        raise SourceRefusal(
            f"Python source has {count} tokens, over the {MAX_TOKENS}-token limit.",
            excess_line,
            hint=hint,
        )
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
        if adapter is NODE_ID:
            raise SourceRefusal(
                "Identifiers must be 1 to 64 lowercase ASCII letters, digits, "
                "or underscores starting with a lowercase letter.",
                line,
            ) from None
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
                hint="Supported keywords: "
                + ", ".join(sorted(required.union(optional)))
                + "."
                if unknown_code == "DSL011"
                else None,
            )
        result[name] = keyword.value
    if not required <= result.keys():
        raise SourceRefusal(
            "This declaration is missing a required keyword.", call.lineno, missing_code
        )
    return result


def check_graph_statements(function: ast.FunctionDef, *, branching: bool) -> None:
    for statement in function.body:
        if not isinstance(statement, ast.Assign | ast.Expr):
            raise SourceRefusal(
                "Control flow and other Python statements are unsupported in graph "
                "definitions. Use only DSL assignments and expressions.",
                statement.lineno,
            )
        for call in ast.walk(statement):
            if (
                not isinstance(call, ast.Call)
                or not isinstance(call.func, ast.Attribute)
                or not is_name(call.func.value, "node")
            ):
                continue
            operation = call.func.attr
            if operation not in (
                "agent",
                "command",
                "transform",
                "human_input",
                "check",
                "subgraph",
            ):
                raise SourceRefusal(
                    "Unsupported node.* operation. Check the node method name.",
                    call.lineno,
                )
            if branching and operation == "human_input":
                raise SourceRefusal(
                    "node.human_input(...) is unsupported in a branch. "
                    "Use terminal report commands for both targets.",
                    call.lineno,
                )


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
    if isinstance(statement, ast.Expr) and is_node_call(statement.value, "agent"):
        raise SourceRefusal(
            "Assign the node.agent(...) call to a variable.", statement.lineno
        )
    raise SourceRefusal(
        "Assign each node call to a distinct local name.", statement.lineno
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
    raise SourceRefusal(f"Use node.{kind}(...) with one positional node ID.", line)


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
    if commit_reference:
        if not declares_output(output, "change", "VcsRef"):
            raise SourceRefusal(
                "Declare the agent change as VcsRef.", output.lineno, "DSL003"
            )
        fixed_value(config["harness"], "claude")
        trust = config["trust_repo_config"]
        if not isinstance(trust, ast.Constant) or trust.value is not False:
            raise SourceRefusal("Set trust_repo_config to False.", trust.lineno)
    elif (
        isinstance(output, ast.Dict)
        and any(isinstance(key, ast.Name) for key in output.keys)
    ) or not declares_output(output, "summary", "StructuredOutput"):
        raise SourceRefusal(
            'The agent output key must be named "summary". '
            'Use output={"summary": StructuredOutput}.',
            output.lineno,
        )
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
    for keyword in call.keywords:
        if keyword.arg == "retry":
            raise SourceRefusal(
                FEEDBACK_RETRY_REFUSAL, keyword.lineno, "DSL011", FEEDBACK_RETRY_HINT
            )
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


def _require_producer(name: ast.Name, producers: Collection[str]) -> None:
    if name.id not in producers:
        raise SourceRefusal(
            "Unknown producer. Use a node variable assigned before this step.",
            name.lineno,
            "DSL003",
        )


def _output_binding(
    value: ast.expr,
    producers: Collection[str],
    output: Literal["summary", "change", "report", "winner"],
) -> str:
    if not isinstance(value, ast.Attribute) or not isinstance(value.value, ast.Name):
        raise SourceRefusal(
            f"Bind this input directly to producer.{output}.", value.lineno, "DSL003"
        )
    _require_producer(value.value, producers)
    if value.attr != output:
        raise SourceRefusal(
            f"Invalid producer output. Use .{output} for this input.",
            value.lineno,
            "DSL003",
        )
    return value.value.id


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
                key: agents[_output_binding(value, agents, "summary")]
                for key, value in refs.items()
                if key != "data"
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
        if "data" in refs and literal(refs["data"], inputs.lineno) == "$params":
            _output_binding(refs[mode.value], (producer.binding,), "summary")
            return Report(target, mode, name, statement.lineno)
    raise SourceRefusal(
        "Bind data to $params and the report input to the agent summary.",
        inputs.lineno,
        "DSL003",
    )


def branch_calls(statement: ast.stmt) -> tuple[ast.Call, ast.Call] | None:
    if (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Call)
        and is_name(statement.value.func.func, "branch")
        and len(statement.value.func.args) == 2
        and len(statement.value.keywords) == 1
    ):
        return statement.value.func, statement.value
    return None


def branch_statement(
    statement: ast.stmt, reports: tuple[Report, ...], binding: str, producer: Agent
) -> ReportBranch:
    calls = branch_calls(statement)
    if calls is None:
        raise SourceRefusal(
            "Declare a branch with one named input.", statement.lineno, "DSL003"
        )
    call, bound = calls
    targets = fields(call, {"then", "else_"})
    name = ir_literal(call.args[0], NODE_ID)
    if name in {producer.name, *(report.name for report in reports)}:
        raise SourceRefusal("Node IDs must be distinct.", call.lineno, "DSL002")
    key = bound.keywords[0].arg
    if key is None:
        raise SourceRefusal("Name the branch input.", bound.lineno, "DSL003")
    value = bound_fields(bound, {key})[key]
    _output_binding(value, (binding,), "summary")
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


def local_harness(harness: ast.expr) -> str:
    value = literal(harness, harness.lineno)
    if value not in ("codex", "pi"):
        raise SourceRefusal('Select harness="codex" or harness="pi".', harness.lineno)
    return value


def parameter_agent(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
    draft: ParameterAgent | None = None,
) -> ParameterAgent:
    binding, source = assignment(statement, reserved_names)
    call = node_call(source, "agent", source.lineno)
    config = fields(call, {"harness", "prompt", "inputs", "output", "output_schema"})
    local_harness(config["harness"])
    inputs = config["inputs"]
    refs = (
        {
            literal(key, inputs.lineno): item
            for key, item in zip(inputs.keys, inputs.values, strict=True)
        }
        if isinstance(inputs, ast.Dict)
        else {}
    )
    if draft is None:
        if not (
            isinstance(inputs, ast.Dict)
            and len(inputs.keys) == 1
            and refs.keys() == {"data"}
            and literal(refs["data"], inputs.lineno) == "$params"
        ):
            raise SourceRefusal(
                "Bind input key 'data' to $params.",
                inputs.lineno,
                "DSL003",
                hint='Use inputs={"data": "$params"}.',
            )
    elif not (
        isinstance(inputs, ast.Dict)
        and len(inputs.keys) == 2
        and refs.keys() == {"data", "draft"}
        and literal(refs["data"], inputs.lineno) == "$params"
        and isinstance(summary := refs["draft"], ast.Attribute)
        and is_name(summary.value, draft.binding)
        and summary.attr == "summary"
    ):
        raise SourceRefusal(
            "Bind data to $params and draft to the first agent's whole summary.",
            inputs.lineno,
            "DSL003",
        )
    output_schema = schema_argument(
        config["output_schema"], models, include_dialect=True
    )
    return ParameterAgent(
        binding,
        agent(call, config, commit_reference=False),
        output_schema,
        draft.agent.name if draft else None,
    )


def checked_step(
    function: ast.FunctionDef,
    reserved: frozenset[str],
    initial: ParameterAgent,
    params: JsonObject,
) -> InboxStep:
    if function.name != "support_topic" or not valid_params(params):
        raise SourceRefusal(
            "Use support_topic with one required message string.",
            function.lineno,
            "DSL016",
        )
    agent = initial.agent
    if (
        agent.name != "classify"
        or agent.harness != "codex"
        or not same_descriptor(initial.output_schema, ANSWER_SCHEMA)
    ):
        raise SourceRefusal(
            "Require Codex classify, topic and a quote of 1 to 160 characters.",
            agent.line,
            "DSL016",
        )
    proof, check = assignment(function.body[1], reserved | {initial.binding})
    node_call(check, "check", check.lineno)
    args = fields(check, {"rule", "inputs", "source", "quote"})
    for value, expected in (
        (check.args[0], "quote_source"),
        (args["rule"], RULE),
        (args["source"], SOURCE),
        (args["quote"], QUOTE),
    ):
        if literal(value, value.lineno) != expected:
            raise SourceRefusal(
                f"Use {expected} for this quote check.", value.lineno, "DSL003"
            )
    inputs = args["inputs"]
    refs = (
        {
            literal(key, inputs.lineno): value
            for key, value in zip(inputs.keys, inputs.values, strict=True)
        }
        if isinstance(inputs, ast.Dict)
        else {}
    )
    if (
        not isinstance(inputs, ast.Dict)
        or len(inputs.keys) != 2
        or refs.keys() != {"data", "answer"}
        or literal(refs["data"], inputs.lineno) != "$params"
    ):
        raise SourceRefusal(
            "Bind data to $params and answer to classify's summary.",
            inputs.lineno,
            "DSL003",
        )
    _output_binding(refs["answer"], {initial.binding}, "summary")
    last = function.body[2]
    if not isinstance(last, ast.Expr) or not is_node_call(last.value, "human_input"):
        raise SourceRefusal(
            "End the checked graph with node.human_input.", last.lineno, "DSL016"
        )
    step = last.value
    review = fields(step, {"result", "question", "evidence"})
    _output_binding(review["evidence"], {proof}, "report")
    question = literal(review["question"], step.lineno)
    if (
        ir_literal(step.args[0], NODE_ID) != "review"
        or not is_name(review["result"], initial.binding)
        or not question.strip()
        or len(question) > 512
        or not question.isprintable()
    ):
        raise SourceRefusal(
            "Use review with the original agent and a short printable question.",
            step.lineno,
            "DSL003",
        )
    return InboxStep("classify", "review", question)


def parameter_graph(
    function: ast.FunctionDef,
    decorator: ast.Call,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
    *,
    branching: bool,
) -> ParameterGraph:
    if branching and len(function.body) < 4:
        raise SourceRefusal(
            "Declare one agent, two terminal commands and a final branch(...).",
            function.lineno,
        )
    if branching and len(function.body) > 4:
        for statement, following in pairwise(function.body):
            if branch_calls(statement) is not None:
                raise SourceRefusal(
                    "No statements are allowed after branch(...). Branch targets "
                    "must be terminal steps.",
                    following.lineno,
                )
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
    checked = _checked_graph(function.body)
    if checked:
        review = checked_step(function, reserved_names, initial, params)
    elif (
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
    elif len(function.body) == 3 or (
        len(function.body) == 2
        and isinstance(last, ast.Assign)
        and is_node_call(last.value, "agent")
    ):
        chained = len(function.body) == 2
        sibling = parameter_agent(
            function.body[1],
            reserved_names | {binding},
            models,
            draft=initial if chained else None,
        )
        if sibling.agent.name == producer.name:
            raise SourceRefusal(
                "Node IDs must be distinct.", sibling.agent.line, "DSL002"
            )
        agents = (initial, sibling)
        if not chained:
            join = joined_report(last, reserved_names, agents)
    elif len(function.body) == 2 or branching:
        first = feedback_report(function.body[1], reserved_names, initial)
        reports = (first,)
        if branching:
            second = feedback_report(
                function.body[2], reserved_names | {first.binding}, initial
            )
            if second.name == first.name:
                raise SourceRefusal("Node IDs must be distinct.", second.line, "DSL002")
            reports = (*reports, second)
            if len(function.body) > 4:
                raise SourceRefusal(
                    "Only one agent and two commands may appear before branch(...).",
                    function.body[3].lineno,
                )
            branch = branch_statement(function.body[3], reports, binding, producer)
    elif len(function.body) != 1:
        raise SourceRefusal("Unexpected graph statement.", last.lineno)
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
        checked,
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
    _output_binding(value, (agent_binding,), "change")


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


def _command_args(value: ast.expr, line: int) -> tuple[str, ...]:
    if not isinstance(value, ast.List) or not value.elts:
        raise SourceRefusal(
            "Declare a nonempty list of command argument strings.", value.lineno
        )
    return tuple(literal(item, line) for item in value.elts)


def _bound_output_ref(
    value: ast.expr,
    agents: Mapping[str, CandidateAgent],
    benchmarks: Mapping[str, CandidateBenchmark],
    selector: CandidateSelector | None,
) -> tuple[str, str, str]:
    if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
        binding = value.value.id
        if binding in agents:
            _output_binding(value, agents, "change")
            return ("VcsRef", agents[binding].agent.name, "change")
        if selector is not None and binding == selector.binding:
            _output_binding(value, (selector.binding,), "winner")
            return ("StructuredOutput", selector.name, "winner")
        _output_binding(value, benchmarks, "report")
        return ("StructuredOutput", benchmarks[binding].name, "report")
    if isinstance(value, ast.Name):
        if value.id in benchmarks:
            return ("CommandResult", benchmarks[value.id].name, "result")
        if selector is not None and value.id == selector.binding:
            return ("CommandResult", selector.name, "result")
    raise SourceRefusal(
        "Bind a declared candidate change, benchmark report, or command result.",
        value.lineno,
        "DSL003",
    )


def _candidate_agent(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
) -> CandidateAgent:
    binding, source = assignment(statement, reserved_names)
    call = node_call(source, "agent", statement.lineno)
    config = fields(
        call,
        {"harness", "prompt", "output", "trust_repo_config"},
        optional=("inputs", "output_schema"),
    )
    fixed_value(config["harness"], "claude")
    trust = config["trust_repo_config"]
    if not isinstance(trust, ast.Constant) or trust.value is not False:
        raise SourceRefusal("Set trust_repo_config to False.", trust.lineno)
    output = config["output"]
    if not isinstance(output, ast.Dict):
        raise SourceRefusal(
            "Declare candidate outputs as a dict literal.", output.lineno, "DSL003"
        )
    output_map = {
        literal(key, output.lineno): item
        for key, item in zip(output.keys, output.values, strict=True)
    }
    if len(output_map) != len(output.keys):
        raise SourceRefusal("Use each output key once.", output.lineno, "DSL003")
    has_summary = "summary" in output_map
    if set(output_map) not in ({"change"}, {"change", "summary"}):
        raise SourceRefusal(
            "Declare change as VcsRef and optional summary as StructuredOutput.",
            output.lineno,
            "DSL003",
        )
    if not is_name(output_map["change"], "VcsRef"):
        raise SourceRefusal(
            "Declare the agent change as VcsRef.", output_map["change"].lineno, "DSL003"
        )
    if has_summary and not is_name(output_map["summary"], "StructuredOutput"):
        raise SourceRefusal(
            "Declare the agent summary as StructuredOutput.",
            output_map["summary"].lineno,
            "DSL003",
        )
    output_schema: JsonObject | None = None
    if has_summary:
        if "output_schema" not in config:
            raise SourceRefusal(
                "Declare output_schema for candidate summary output.", call.lineno
            )
        output_schema = schema_argument(
            config["output_schema"], models, include_dialect=True
        )
        if output_schema.get("type") != "object":
            raise SourceRefusal(
                "Candidate output_schema must allow an object.",
                config["output_schema"].lineno,
            )
    elif "output_schema" in config:
        raise SourceRefusal(
            "Declare summary output when setting output_schema.",
            config["output_schema"].lineno,
        )
    uses_params = False
    if "inputs" in config:
        inputs = config["inputs"]
        if (
            isinstance(inputs, ast.Dict)
            and len(inputs.keys) == 1
            and literal(inputs.keys[0], inputs.lineno) == "data"
            and literal(inputs.values[0], inputs.lineno) == "$params"
        ):
            uses_params = True
        else:
            raise SourceRefusal(
                "Bind candidate inputs data to $params.", inputs.lineno, "DSL003"
            )
    return CandidateAgent(
        binding,
        Agent(
            ir_literal(call.args[0], NODE_ID),
            "claude",
            literal(config["prompt"], call.lineno),
            call.lineno,
        ),
        output_schema,
        uses_params,
    )


def _candidate_benchmark(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    agents: Mapping[str, CandidateAgent],
) -> CandidateBenchmark:
    binding, source = assignment(statement, reserved_names)
    call = node_call(source, "command", statement.lineno, require_inputs=True)
    inputs = bound_fields(source, {"change"})
    candidate_binding = _output_binding(inputs["change"], agents, "change")
    config = fields(call, {"cmd", "workspace", "output", "output_file"})
    workspace = config["workspace"]
    if _output_binding(workspace, agents, "change") != candidate_binding:
        raise SourceRefusal(
            "Bind workspace and change to the same candidate's .change output.",
            workspace.lineno,
            "DSL003",
        )
    output = config["output"]
    if not declares_output(output, "report", "StructuredOutput"):
        raise SourceRefusal(
            "Declare the benchmark report as StructuredOutput.", output.lineno
        )
    output_file = literal(config["output_file"], config["output_file"].lineno)
    if not output_file.strip():
        raise SourceRefusal(
            "Declare a nonempty benchmark output_file.", config["output_file"].lineno
        )
    return CandidateBenchmark(
        binding,
        ir_literal(call.args[0], NODE_ID),
        _command_args(config["cmd"], call.lineno),
        agents[candidate_binding].agent.name,
        output_file,
        call.lineno,
    )


def _candidate_selector(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    agents: Mapping[str, CandidateAgent],
    benchmarks: Mapping[str, CandidateBenchmark],
) -> CandidateSelector:
    binding, source = assignment(statement, reserved_names)
    call = node_call(source, "command", statement.lineno, require_inputs=True)
    if source.args or not source.keywords:
        raise SourceRefusal("Bind selector inputs by keyword.", source.lineno, "DSL003")
    config = fields(call, {"cmd", "output", "output_file"})
    output = config["output"]
    if not declares_output(output, "winner", "StructuredOutput"):
        raise SourceRefusal(
            "Declare the selector winner as StructuredOutput.", output.lineno
        )
    output_file = literal(config["output_file"], config["output_file"].lineno)
    if not output_file.strip():
        raise SourceRefusal(
            "Declare a nonempty selector output_file.", config["output_file"].lineno
        )
    resolved: list[tuple[str, str, str, str]] = []
    seen_keys: set[str] = set()
    seen_changes: set[str] = set()
    seen_reports: set[str] = set()
    seen_gates: set[str] = set()
    for keyword in source.keywords:
        if keyword.arg is None or keyword.arg in seen_keys:
            raise SourceRefusal("Use each explicit keyword once.", keyword.lineno)
        seen_keys.add(keyword.arg)
        key = ir_value(keyword.arg, NODE_ID, keyword.lineno)
        type_name, from_node, out_name = _bound_output_ref(
            keyword.value, agents, benchmarks, None
        )
        if type_name == "VcsRef":
            if from_node in seen_changes:
                raise SourceRefusal(
                    "Bind each candidate change once.", keyword.lineno, "DSL003"
                )
            seen_changes.add(from_node)
        elif type_name == "StructuredOutput":
            if from_node in seen_reports:
                raise SourceRefusal(
                    "Bind each benchmark report once.", keyword.lineno, "DSL003"
                )
            seen_reports.add(from_node)
        else:
            if from_node in seen_gates:
                raise SourceRefusal(
                    "Bind each benchmark result once.", keyword.lineno, "DSL003"
                )
            seen_gates.add(from_node)
        resolved.append((key, type_name, from_node, out_name))
    expected_candidates = {item.agent.name for item in agents.values()}
    expected_benchmarks = {item.name for item in benchmarks.values()}
    if (
        seen_changes != expected_candidates
        or seen_reports != expected_benchmarks
        or seen_gates != expected_benchmarks
    ):
        raise SourceRefusal(
            "Bind all candidate changes, benchmark reports, and benchmark results.",
            source.lineno,
            "DSL003",
        )
    return CandidateSelector(
        binding,
        ir_literal(call.args[0], NODE_ID),
        _command_args(config["cmd"], call.lineno),
        tuple(resolved),
        output_file,
        call.lineno,
    )


def _candidate_approval(
    statement: ast.stmt,
    agents: Mapping[str, CandidateAgent],
    benchmarks: Mapping[str, CandidateBenchmark],
    selector: CandidateSelector,
) -> CandidateApproval:
    if (
        not isinstance(statement, ast.Expr)
        or not isinstance(statement.value, ast.Call)
        or not isinstance(statement.value.func, ast.Call)
        or not is_name(statement.value.func.func, "approval")
        or len(statement.value.func.args) != 1
    ):
        raise SourceRefusal(
            "Declare a bound VCS approval with draft=True.", statement.lineno
        )
    bind = statement.value
    call = statement.value.func
    if bind.args or not bind.keywords:
        raise SourceRefusal("Bind approval inputs by keyword.", bind.lineno, "DSL003")
    config = fields(call, {"channel", "timeout", "on_expiry", "binds", "draft"})
    fixed_value(config["channel"], "vcs")
    fixed_value(config["on_expiry"], "fail")
    draft = config["draft"]
    if not isinstance(draft, ast.Constant) or draft.value is not True:
        raise SourceRefusal("Set draft=True for VCS approval.", draft.lineno)
    resolved: list[tuple[str, str, str, str]] = []
    seen_keys: set[str] = set()
    seen_changes: set[str] = set()
    seen_gates: set[str] = set()
    expected_gate_paths: set[str] = {"inputs.gate"}
    has_winner = False
    has_gate = False
    for keyword in bind.keywords:
        if keyword.arg is None or keyword.arg in seen_keys:
            raise SourceRefusal("Use each explicit keyword once.", keyword.lineno)
        seen_keys.add(keyword.arg)
        key = ir_value(keyword.arg, NODE_ID, keyword.lineno)
        if key == "gate":
            gate = keyword.value
            if not is_name(gate, selector.binding):
                producer = gate.value if isinstance(gate, ast.Attribute) else gate
                if isinstance(producer, ast.Name):
                    _require_producer(
                        producer, {*agents, *benchmarks, selector.binding}
                    )
                raise SourceRefusal(
                    "Bind gate to the selector variable without an attribute.",
                    gate.lineno,
                    "DSL003",
                )
            resolved.append((key, "CommandResult", selector.name, "result"))
            has_gate = True
            continue
        type_name, from_node, out_name = _bound_output_ref(
            keyword.value, agents, benchmarks, selector
        )
        if key == "winner":
            if (
                type_name != "StructuredOutput"
                or from_node != selector.name
                or out_name != "winner"
            ):
                raise SourceRefusal(
                    "Bind winner to the selector winner output.",
                    keyword.lineno,
                    "DSL003",
                )
            has_winner = True
        elif type_name == "VcsRef":
            if from_node in seen_changes:
                raise SourceRefusal(
                    "Bind each candidate change once.", keyword.lineno, "DSL003"
                )
            seen_changes.add(from_node)
        elif type_name == "CommandResult" and from_node != selector.name:
            if from_node in seen_gates:
                raise SourceRefusal(
                    "Bind each benchmark result once.", keyword.lineno, "DSL003"
                )
            seen_gates.add(from_node)
            expected_gate_paths.add(f"inputs.{key}")
        else:
            raise SourceRefusal(
                "Unsupported approval input binding.", keyword.lineno, "DSL003"
            )
        resolved.append((key, type_name, from_node, out_name))
    expected_candidates = {item.agent.name for item in agents.values()}
    expected_benchmarks = {item.name for item in benchmarks.values()}
    if (
        not has_winner
        or not has_gate
        or seen_changes != expected_candidates
        or seen_gates != expected_benchmarks
    ):
        raise SourceRefusal(
            "Bind winner, selector gate, all candidate changes, and benchmark results.",
            bind.lineno,
            "DSL003",
        )
    binds = config["binds"]
    if not isinstance(binds, ast.Dict) or len(binds.keys) != 2:
        raise SourceRefusal(
            "Bind vcs_ref and gate_digests on the approval.", binds.lineno, "DSL003"
        )
    bind_map = {
        literal(k, binds.lineno): v
        for k, v in zip(binds.keys, binds.values, strict=True)
    }
    vcs_ref = bind_map.get("vcs_ref")
    gate_digests = bind_map.get("gate_digests")
    if (
        vcs_ref is None
        or literal(vcs_ref, vcs_ref.lineno) != "inputs.winner.change"
        or not isinstance(gate_digests, ast.List)
    ):
        raise SourceRefusal(
            "Bind vcs_ref to inputs.winner.change and list all gate_digests.",
            binds.lineno,
            "DSL003",
        )
    digest_values = tuple(literal(item, item.lineno) for item in gate_digests.elts)
    if (
        len(digest_values) != len(expected_gate_paths)
        or set(digest_values) != expected_gate_paths
    ):
        raise SourceRefusal(
            "Include every selector and benchmark gate digest exactly once.",
            gate_digests.lineno,
            "DSL003",
        )
    return CandidateApproval(
        ir_literal(call.args[0], NODE_ID),
        ir_literal(config["timeout"], DURATION),
        tuple(resolved),
        "inputs.winner.change",
        digest_values,
        call.lineno,
    )


def candidate_graph(
    function: ast.FunctionDef,
    decorator: ast.Call,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
) -> CandidateGraph:
    config = fields(
        decorator,
        {"namespace", "repo", "rev", "runtime", "vcs"},
        "DSL016",
        optional=("params",),
    )
    fixed_value(config["runtime"], "local")
    fixed_value(config["vcs"], "git")
    params: JsonObject = (
        schema_argument(config["params"], models, include_dialect=False)
        if "params" in config
        else {"type": "object", "properties": {}, "additionalProperties": False}
    )
    if not permits_parameter_object(params):
        raise SourceRefusal(
            "The parameter schema must allow an object.", config["params"].lineno
        )
    body = function.body
    if len(body) < 6 or len(body) % 2 != 0:
        raise SourceRefusal(
            "Declare candidate agents, benchmarks, one selector, and approval.",
            function.lineno,
        )
    count = (len(body) - 2) // 2
    used_bindings = set(reserved_names)
    used_node_ids: set[str] = set()
    agents: dict[str, CandidateAgent] = {}
    for statement in body[:count]:
        item = _candidate_agent(statement, frozenset(used_bindings), models)
        if item.agent.name in used_node_ids:
            raise SourceRefusal("Node IDs must be distinct.", item.agent.line, "DSL002")
        used_bindings.add(item.binding)
        used_node_ids.add(item.agent.name)
        agents[item.binding] = item
    benchmarks: dict[str, CandidateBenchmark] = {}
    benchmarked_candidates: set[str] = set()
    for statement in body[count : 2 * count]:
        item = _candidate_benchmark(statement, frozenset(used_bindings), agents)
        if item.name in used_node_ids:
            raise SourceRefusal("Node IDs must be distinct.", item.line, "DSL002")
        if item.candidate_name in benchmarked_candidates:
            raise SourceRefusal(
                "Declare one benchmark command per candidate.", item.line, "DSL003"
            )
        benchmarked_candidates.add(item.candidate_name)
        used_bindings.add(item.binding)
        used_node_ids.add(item.name)
        benchmarks[item.binding] = item
    selector = _candidate_selector(
        body[2 * count], frozenset(used_bindings), agents, benchmarks
    )
    if selector.name in used_node_ids:
        raise SourceRefusal("Node IDs must be distinct.", selector.line, "DSL002")
    used_node_ids.add(selector.name)
    approval_node = _candidate_approval(body[-1], agents, benchmarks, selector)
    if approval_node.name in used_node_ids:
        raise SourceRefusal("Node IDs must be distinct.", approval_node.line, "DSL002")
    return CandidateGraph(
        ir_value(function.name, NODE_ID, function.lineno),
        ir_literal(config["namespace"], NODE_ID),
        literal(config["repo"], decorator.lineno),
        literal(config["rev"], decorator.lineno),
        params,
        tuple(agents.values()),
        tuple(benchmarks.values()),
        selector,
        approval_node,
        function.lineno,
    )


def _artifact_names(*, commit_reference: bool, candidate_mode: bool) -> frozenset[str]:
    if candidate_mode:
        return frozenset({"StructuredOutput", "VcsRef"})
    return frozenset({"VcsRef" if commit_reference else "StructuredOutput"})


def graph_function(
    module: ast.Module,
) -> tuple[ast.FunctionDef, bool, bool, bool, dict[str, ModelSpec], frozenset[str]]:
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
    branching = any(
        item.module == "kora" and any(alias.name == "branch" for alias in item.names)
        for item in import_statements
    )
    imports = {
        alias.name
        for item in import_statements
        if item.module == "kora"
        for alias in item.names
    }
    parameterized = "approval" not in imports
    helpers: set[str] = (
        imports & {"select", "optional", "branch", "subgraph"}
        if parameterized
        else set()
    )
    required = {
        "kora": {"graph", "node"} | helpers
        if parameterized
        else {"approval", "graph", "node"},
        "kora.artifacts": {"StructuredOutput"},
    }
    optional_modules: dict[str, frozenset[str]] = {
        "pydantic": SUPPORTED_PYDANTIC_IMPORTS,
        "typing": SUPPORTED_TYPING_IMPORTS,
    }
    commit_reference = False
    candidate_mode = False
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
            if (
                parameterized
                and module_name == "kora.artifacts"
                and len(statement.names) == 2
                and imported == {"VcsRef", "StructuredOutput"}
            ):
                helpers.add("VcsRef")
                continue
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
            if (
                not candidate_mode
                and not parameterized
                and not branching
                and module_name == "kora.artifacts"
                and len(statement.names) == 2
                and all(alias.asname is None for alias in statement.names)
                and imported == {"StructuredOutput", "VcsRef"}
            ):
                candidate_mode = True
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
    if parameterized and not any(
        isinstance(part, ast.Name) and part.id == "StructuredOutput"
        for part in ast.walk(module)
    ):
        required.pop("kora.artifacts", None)
    if required:
        raise SourceRefusal("Declare one graph function after the imports.")
    if not isinstance(trailing, ast.FunctionDef):
        raise SourceRefusal("Declare one synchronous graph function.", trailing.lineno)
    model_statements = body_statements[:-1]
    if "subgraph" in helpers:
        model_statements = [
            statement
            for statement in model_statements
            if not isinstance(statement, ast.FunctionDef)
        ]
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
    extra_reserved = frozenset(pydantic_names | typing_names | helpers)
    branch_names: frozenset[str] = frozenset({"branch"}) if branching else frozenset()
    artifact_names = _artifact_names(
        commit_reference=commit_reference, candidate_mode=candidate_mode
    )
    reserved_names: frozenset[str] = (
        RESERVED_NAMES | artifact_names | branch_names | extra_reserved
    )
    models = parse_model_classes(
        model_statements,
        reserved_names=reserved_names,
        pydantic_names=frozenset(pydantic_names),
        typing_names=frozenset(typing_names),
    )
    return (
        trailing,
        commit_reference,
        branching,
        candidate_mode,
        models,
        extra_reserved,
    )


def _checked_graph(body: list[ast.stmt]) -> bool:
    return (
        len(body) == 3
        and isinstance(body[1], ast.Assign)
        and is_node_call(body[1].value, "check")
    )


def _legacy_graph(body: list[ast.stmt], branching: bool) -> bool:
    if _checked_graph(body):
        return True
    last = body[-1]
    if isinstance(last, ast.Expr) and is_node_call(last.value, "human_input"):
        return len(body) == 2
    if any(
        isinstance(part, ast.keyword) and part.arg == "retry"
        for stmt in body
        for part in ast.walk(stmt)
    ):
        return False
    if branching and any(branch_calls(statement) for statement in body):
        return True
    if len(body) not in (2, 3):
        return False
    roles: list[str] = []
    for statement in body:
        if not isinstance(statement, ast.Assign):
            return False
        call = statement.value
        if not isinstance(call, ast.Call):
            return False
        config = {key.arg: key.value for key in call.keywords}
        if is_node_call(call, "command") and "cmd" in config:
            inputs = config.get("inputs")
            if not isinstance(inputs, ast.Dict):
                return False
            keys = {literal(key, inputs.lineno) for key in inputs.keys}
            if keys == {"data", "left", "right"}:
                roles.append("comparison")
            elif keys in (
                {"data", "groups"},
                {"data", "matches"},
                {"data", "suggestions"},
            ):
                roles.append("report")
            else:
                return False
        elif is_node_call(call, "agent"):
            if (
                "trigger_rule" in config
                or "output" not in config
                or not declares_output(config["output"], "summary", "StructuredOutput")
            ):
                return False
            match config.get("inputs"):
                case ast.Dict(
                    keys=[ast.Constant(value="data")],
                    values=[ast.Constant(value="$params")],
                ):
                    roles.append("agent")
                case _:
                    return False
        else:
            return False
    if branching:
        return roles == ["agent", "report", "report"]
    return roles in (["agent", "report"], ["agent", "agent", "comparison"])


def graph_syntax(
    source: str,
) -> "GraphSyntax | ParameterGraph | CandidateGraph | DagSyntax":
    preflight(source)
    try:
        module = ast.parse(source, filename="<graph-source>")
    except SyntaxError as error:
        raise SourceRefusal("Python source has invalid syntax.", error.lineno) from None
    except RecursionError:
        raise SourceRefusal(
            "Python source exceeds the parser's structural limit."
        ) from None
    (
        function,
        commit_reference,
        branching,
        candidate_mode,
        models,
        extra_reserved,
    ) = graph_function(module)
    artifact_names = _artifact_names(
        commit_reference=commit_reference, candidate_mode=candidate_mode
    )
    reserved_names = (
        RESERVED_NAMES | artifact_names | extra_reserved | frozenset(models)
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
    check_graph_statements(function, branching=branching)
    personal = not any(
        isinstance(item, ast.ImportFrom)
        and item.module == "kora"
        and any(alias.name == "approval" for alias in item.names)
        for item in module.body
    )
    if personal:
        if len(function.body) > MAX_NODES:
            raise SourceRefusal(
                "Declare at most 32 nodes.", function.body[MAX_NODES].lineno
            )
        if "subgraph" not in extra_reserved and _legacy_graph(function.body, branching):
            return parameter_graph(
                function, decorator, reserved_names, models, branching=branching
            )
        bodies = [
            item for item in module.body[:-1] if isinstance(item, ast.FunctionDef)
        ]
        return _dag(function, decorator, reserved_names, models, extra_reserved, bodies)
    if candidate_mode:
        return candidate_graph(function, decorator, reserved_names, models)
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


@dataclass(frozen=True, slots=True)
class DagSyntax:
    name: str
    namespace: str
    params: JsonObject
    nodes: dict[str, JsonObject]
    line: int
    subgraphs: JsonObject


def _port(output: ast.expr | None, default: str, reserved: str) -> str:
    if output is None:
        return default
    if (
        isinstance(output, ast.Dict)
        and len(output.keys) == 1
        and is_name(output.values[0], "StructuredOutput")
    ):
        key = output.keys[0]
        if isinstance(key, ast.Constant):
            port = ir_literal(key, NODE_ID)
            if port != reserved:
                return port
    raise SourceRefusal(
        f"Declare one literal StructuredOutput port distinct from {reserved}.",
        output.lineno,
    )


def _reference(
    expression: ast.expr,
    names: dict[str, tuple[str, str | None]],
    imports: frozenset[str],
) -> JsonObject:
    ref: JsonObject = {"type": "StructuredOutput"}
    value = expression
    if isinstance(value, ast.Call) and is_name(value.func, "optional"):
        if "optional" not in imports or len(value.args) != 1 or value.keywords:
            raise SourceRefusal(
                "Import optional and wrap one branch output.", value.lineno, "DSL003"
            )
        ref["optional"] = True
        value = value.args[0]
    if isinstance(value, ast.Call) and is_name(value.func, "select"):
        if "select" not in imports or len(value.args) != 2 or value.keywords:
            raise SourceRefusal(
                "Import select and pass a reference and dotted path.",
                value.lineno,
                "DSL003",
            )
        value, path = value.args
        try:
            ref["path"] = path_text(literal(path, path.lineno))
        except InvalidTransform:
            raise SourceRefusal(
                "Select a dotted object path.", path.lineno, "DSL003"
            ) from None
    if isinstance(value, ast.Constant) and value.value == "$params":
        if ref.get("optional"):
            raise SourceRefusal(
                "Parameters cannot be optional.", value.lineno, "DSL003"
            )
        ref["from"] = "$params"
    elif isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
        if value.value.id not in names:
            raise SourceRefusal(
                "Unknown producer. Use a declared node variable.",
                value.lineno,
                "DSL003",
            )
        name, output = names[value.value.id]
        if output != value.attr:
            raise SourceRefusal(
                "Unknown output port. Bind the producer's StructuredOutput.",
                value.lineno,
                "DSL003",
            )
        ref.update({"from": name, "output": output})
    else:
        raise SourceRefusal(
            "Bind $params or a named producer output.", value.lineno, "DSL003"
        )
    return ref


def _branch_config(
    config: dict[str, ast.expr],
    names: dict[str, tuple[str, str | None]],
    line: int,
    *,
    body: bool,
) -> JsonObject:
    def targets(value: ast.expr) -> list[JsonValue]:
        items = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
        if not items:
            raise SourceRefusal("Choose at least one target.", value.lineno, "DSL003")
        result: list[JsonValue] = []
        for item in items:
            if (
                body
                and isinstance(item, ast.Constant)
                and item.value == "$fail_attempt"
            ):
                result.append("$fail_attempt")
                continue
            if not isinstance(item, ast.Name) or item.id not in names:
                raise SourceRefusal(
                    "Use a declared node variable as a branch target.",
                    item.lineno,
                    "DSL003",
                )
            result.append(names[item.id][0])
        return result

    cases: list[JsonValue] = []
    if config.keys() == {"inputs", "when", "then", "otherwise"}:
        cases.append(
            {
                "when": ir_literal(config["when"], EXPRESSION),
                "to": targets(config["then"]),
            }
        )
        default = config["otherwise"]
    elif config.keys() == {"inputs", "cases", "default"}:
        values = config["cases"]
        if not isinstance(values, ast.List | ast.Tuple) or not values.elts:
            raise SourceRefusal("Declare ordered branch cases.", values.lineno)
        for case in values.elts:
            if not isinstance(case, ast.Tuple) or len(case.elts) != 2:
                raise SourceRefusal(
                    "Each case needs a CEL expression and target.", case.lineno
                )
            cases.append(
                {
                    "when": ir_literal(case.elts[0], EXPRESSION),
                    "to": targets(case.elts[1]),
                }
            )
        default = config["default"]
    else:
        raise SourceRefusal("Use when, then and otherwise or cases and default.", line)
    routing: JsonObject = {"cases": cases, "else": targets(default)}
    if body:
        for route in cases:
            if isinstance(route, dict) and route["to"] == ["$fail_attempt"]:
                route["reason"] = "'attempt_failed'"
        if routing["else"] == ["$fail_attempt"]:
            routing["else_reason"] = "'attempt_failed'"
    return routing


def _attempts(value: ast.expr) -> int:
    if (
        not isinstance(value, ast.Constant)
        or type(value.value) is not int
        or not 1 <= value.value <= MAX_ATTEMPTS
    ):
        raise SourceRefusal(
            "Use an integer max_attempts from 1 to 3.", value.lineno, "DSL003"
        )
    return value.value


def _retry(value: ast.expr) -> JsonObject:
    if not isinstance(value, ast.Dict):
        raise SourceRefusal("Declare a literal retry policy.", value.lineno, "DSL003")
    result: JsonObject = {}
    for key, entry in zip(value.keys, value.values, strict=True):
        name = literal(key, value.lineno)
        if name in result or name not in ("max_attempts", "retry_on"):
            raise SourceRefusal(
                "Use only max_attempts and retry_on once each.",
                key.lineno if key else value.lineno,
                "DSL003",
            )
        if name == "max_attempts":
            result[name] = _attempts(entry)
            continue
        if not isinstance(entry, ast.List):
            raise SourceRefusal(
                "Use a list of retryable error classes.", entry.lineno, "DSL003"
            )
        classes: list[JsonValue] = []
        for item in entry.elts:
            error = literal(item, item.lineno)
            if error not in RETRYABLE or error in classes:
                raise SourceRefusal(
                    "Use distinct retryable error classes.", item.lineno, "DSL003"
                )
            classes.append(error)
        result[name] = classes
    if "max_attempts" not in result:
        raise SourceRefusal("Declare max_attempts from 1 to 3.", value.lineno, "DSL003")
    result.setdefault("retry_on", [item.value for item in DEFAULT_RETRY])
    return result


def _dag(
    function: ast.FunctionDef,
    decorator: ast.Call,
    reserved: frozenset[str],
    models: Mapping[str, ModelSpec],
    imports: frozenset[str],
    bodies: list[ast.FunctionDef],
) -> DagSyntax:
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
    definitions: dict[str, ast.FunctionDef] = {}
    for body in bodies:
        args = body.args
        if (
            len(body.decorator_list) != 1
            or not is_name(body.decorator_list[0], "subgraph")
            or body.name in reserved | definitions.keys()
            or body.name == function.name
            or getattr(body, "type_params", ())
            or args.args
            or args.posonlyargs
            or args.kwonlyargs
            or args.vararg
            or args.kwarg
            or body.returns is not None
            or len(body.body) < 2
            or not isinstance(body.body[-1], ast.Return)
        ):
            raise SourceRefusal(
                "Declare a distinct parameterless @subgraph with a final return.",
                body.lineno,
                "DSL003",
            )
        if len(body.body) > MAX_NODES + 1:
            raise SourceRefusal("Declare at most 32 nodes.", body.lineno)
        definitions[ir_value(body.name, NODE_ID, body.lineno)] = body
    subgraphs: JsonObject = {}
    nodes, _, _ = _dag_nodes(
        function.body,
        reserved | frozenset(definitions),
        models,
        imports,
        params,
        definitions,
        subgraphs,
    )
    for name, body in definitions.items():
        if name not in subgraphs:
            raise SourceRefusal(
                "Call each declared subgraph once.", body.lineno, "DSL003"
            )
    return DagSyntax(
        ir_value(function.name, NODE_ID, function.lineno),
        ir_literal(graph["namespace"], NODE_ID),
        params,
        nodes,
        function.lineno,
        subgraphs,
    )


def _transform_config(
    config: dict[str, ast.expr],
    inputs: dict[str, JsonObject],
    schema: JsonObject,
    name: str,
    prefix: tuple[str, ...],
) -> JsonObject:
    op = literal(config["op"], config["op"].lineno)
    source = config["spec"]
    spec = literal_schema(source)
    code = "DSL003"
    try:
        command = builtin_config(op, list(inputs), spec)
        code = "IR028"
        check_operation_types(op, spec, inputs, schema)
    except InvalidProjectField as error:
        line = source.lineno
        if isinstance(source, ast.Dict):
            line = source.values[list(spec).index(error.field)].lineno
        raise SourceRefusal(
            str(error),
            line,
            code,
            project_hint(error.field, schema),
            node=name,
            path=(*prefix, name, *PROJECT_PATH),
        ) from None
    except InvalidTransform as error:
        raise SourceRefusal(str(error), source.lineno, code, node=name) from None
    return command


_Predecessors = dict[str, tuple[int, str | None]]


def _bind_inputs(
    name: str,
    inputs: ast.expr,
    names: dict[str, tuple[str, str | None]],
    imports: frozenset[str],
    schemas: Mapping[str, JsonObject],
    predecessors: _Predecessors,
    prefix: tuple[str, ...],
) -> tuple[JsonObject, dict[str, JsonObject]]:
    if not isinstance(inputs, ast.Dict) or not inputs.keys:
        raise SourceRefusal("Declare named inputs.", inputs.lineno, "DSL003")
    refs: JsonObject = {}
    input_schemas: dict[str, JsonObject] = {}
    for key, value in zip(inputs.keys, inputs.values, strict=True):
        if key is None:
            raise SourceRefusal("Use literal port names.", value.lineno, "DSL003")
        port = ir_literal(key, NODE_ID)
        if port in refs:
            raise SourceRefusal("Declare each input once.", key.lineno, "DSL003")
        input_path = (*prefix, name, "inputs", port)
        try:
            ref = _reference(value, names, imports)
        except SourceRefusal as error:
            finding = error.diagnostic
            raise SourceRefusal(
                finding.message,
                finding.location.line if finding.location else value.lineno,
                finding.code,
                finding.hint,
                node=name,
                path=input_path,
            ) from None
        producer = str(ref["from"])
        if producer != "$params":
            predecessors[producer] = value.lineno, port
        schema = schemas[producer]
        if isinstance(path := ref.get("path"), str):
            try:
                schema = projected_schema(schema, path)
            except InvalidTransform as error:
                raise SourceRefusal(
                    str(error),
                    value.lineno,
                    "DSL003",
                    SELECTION_HINT,
                    node=name,
                    path=(*input_path, "path"),
                ) from None
        input_schemas[port] = schema
        refs[port] = ref
    return refs, input_schemas


def _bind_branch_targets(
    name: str,
    line: int,
    nodes: dict[str, JsonObject],
    predecessors: dict[str, _Predecessors],
) -> None:
    try:
        groups = target_groups(BranchNode.model_validate(nodes[name]))
    except (ValidationError, InvalidTransform):
        raise SourceRefusal(
            "Declare valid distinct branch targets.", line, "DSL003"
        ) from None
    for target in chain.from_iterable(groups):
        if target == "$fail_attempt":
            continue
        if "depends_on" in nodes[target]:
            raise SourceRefusal("Use distinct branch targets.", line, "DSL003")
        nodes[target]["depends_on"] = [name]
        predecessors[target][name] = line, None


def _check_cycles(
    predecessors: Mapping[str, _Predecessors], prefix: tuple[str, ...]
) -> None:
    visiting: set[str] = set()
    verified: set[str] = set()

    def visit(node: str) -> None:
        if node in verified:
            return
        visiting.add(node)
        for previous, (line, port) in predecessors[node].items():
            if previous in visiting:
                suffix = ("inputs", port, "from") if port else ("depends_on",)
                raise SourceRefusal(
                    "Remove the cyclic dependency.",
                    line,
                    "DSL003",
                    f"Check the dependency of {node} on {previous}.",
                    node=node,
                    path=(*prefix, node, *suffix),
                )
            visit(previous)
        visiting.remove(node)
        verified.add(node)

    for name in predecessors:
        visit(name)


def _dag_nodes(
    statements: list[ast.stmt],
    reserved: frozenset[str],
    models: Mapping[str, ModelSpec],
    imports: frozenset[str],
    params: JsonObject,
    definitions: dict[str, ast.FunctionDef] | None,
    subgraphs: JsonObject,
    prefix: tuple[str, ...] = ("graph", "nodes"),
) -> tuple[
    dict[str, JsonObject], dict[str, tuple[str, str | None]], dict[str, JsonObject]
]:
    names: dict[str, tuple[str, str | None]] = {}
    nodes: dict[str, JsonObject] = {}
    schemas = {"$params": params}
    pending: dict[str, dict[str, ast.expr]] = {}
    for statement in statements:
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.BinOp)
            and isinstance(statement.value.op, ast.RShift)
        ):
            raise SourceRefusal(
                "Personal graphs do not support explicit >> edges.",
                statement.lineno,
                hint="Remove >>. The input bindings already set the execution order.",
            )
        if isinstance(statement, ast.Expr) and is_node_call(
            statement.value, "human_input"
        ):
            raise SourceRefusal(
                "Use node.human_input only in a two-step Inbox graph "
                "or a checked review.",
                statement.lineno,
            )
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and is_name(statement.value.func, "branch")
        ):
            call = statement.value
            binding = None
        else:
            binding, call = assignment(statement, reserved | frozenset(names))
        if len(call.args) != 1:
            raise SourceRefusal("Use one positional node ID.", call.lineno)
        name = ir_literal(call.args[0], NODE_ID)
        if name in nodes:
            raise SourceRefusal("Node IDs must be distinct.", call.lineno, "DSL003")
        port = None
        declaration: JsonObject = {
            "source": {"file": SOURCE_LABEL, "line": call.lineno}
        }
        if is_name(call.func, "branch") and "branch" in imports:
            config = fields(
                call,
                {"inputs"},
                optional=("when", "then", "otherwise", "cases", "default"),
            )
            declaration["kind"] = "branch"
        elif is_node_call(call, "subgraph"):
            config = fields(call, {"body", "max_attempts"})
            ref = config["body"]
            if (
                definitions is None
                or not isinstance(ref, ast.Name)
                or ref.id not in definitions
                or ref.id in subgraphs
            ):
                raise SourceRefusal(
                    "Use one declared, non-nested subgraph body per wrapper.",
                    ref.lineno,
                    "DSL003",
                )
            body = definitions[ref.id]
            steps, locals_, body_schemas = _dag_nodes(
                body.body[:-1],
                reserved,
                models,
                imports,
                params,
                None,
                subgraphs,
                ("graph", "subgraphs", ref.id, "nodes"),
            )
            last = body.body[-1]
            if (
                not isinstance(last, ast.Return)
                or not isinstance(last.value, ast.Dict)
                or len(last.value.keys) != 1
                or (key := last.value.keys[0]) is None
            ):
                raise SourceRefusal(
                    "Return one named body output.", last.lineno, "DSL003"
                )
            port = ir_literal(key, NODE_ID)
            export = _reference(last.value.values[0], locals_, imports)
            producer = str(export["from"])
            if producer not in steps or "optional" in export or "path" in export:
                raise SourceRefusal(
                    "Return a complete node output.", last.lineno, "DSL003"
                )
            schemas[name] = body_schemas[producer]
            subgraphs[ref.id] = {
                "source": {"file": SOURCE_LABEL, "line": body.lineno},
                "nodes": dict(steps),
                "outputs": {port: export},
                "retry": {
                    "max_attempts": _attempts(config["max_attempts"]),
                    "retry_on": ["attempt_failed"],
                },
            }
            declaration.update(
                {
                    "kind": "subgraph",
                    "config": {"body": ref.id},
                    "outputs": {
                        port: {"type": "StructuredOutput", "schema": schemas[name]}
                    },
                }
            )
        elif is_node_call(call, "command") and any(
            key.arg == "cmd" for key in call.keywords
        ):
            _, _, inputs = report_call(statement, reserved, ())
            config = {"inputs": inputs}
            port = "report"
            schemas[name] = {"type": "object"}
            declaration.update(
                {
                    "kind": "command",
                    "config": feedback_config(),
                    "outputs": {
                        "result": {"type": "CommandResult"},
                        port: {"type": "StructuredOutput"},
                    },
                }
            )
        else:
            agent_step = is_node_call(call, "agent")
            if not agent_step and not (
                is_node_call(call, "transform") or is_node_call(call, "command")
            ):
                raise SourceRefusal(
                    "Declare an agent, transform or imported branch.", call.lineno
                )
            required = {"inputs", "output_schema"} | (
                {"harness", "prompt"} if agent_step else {"op", "spec"}
            )
            config = fields(
                call,
                required,
                optional=("output", "trigger_rule", "retry", "attempt_invariant"),
            )
            if "retry" in config:
                declaration["retry"] = _retry(config["retry"])
            if "attempt_invariant" in config:
                invariant = config["attempt_invariant"]
                if (
                    definitions is not None
                    or not isinstance(invariant, ast.Constant)
                    or invariant.value is not True
                ):
                    raise SourceRefusal(
                        "Use attempt_invariant=True only inside a subgraph.",
                        invariant.lineno,
                        "DSL003",
                    )
                declaration["attempt_invariant"] = True
            declaration["kind"] = "agent" if agent_step else "command"
            if "trigger_rule" in config:
                rule = config["trigger_rule"]
                trigger = literal(rule, rule.lineno)
                if trigger not in RULES:
                    raise SourceRefusal(
                        "Use all_success, none_failed_min_one_success or one_success.",
                        rule.lineno,
                    )
                declaration["trigger_rule"] = trigger
            native = "session" if agent_step else "result"
            port = _port(
                config.get("output"), "summary" if agent_step else "output", native
            )
            schema = schema_argument(
                config["output_schema"], models, include_dialect=True
            )
            schemas[name] = schema
            output: JsonObject = {"type": "StructuredOutput"}
            if agent_step:
                declaration["config"] = {
                    "harness": local_harness(config["harness"]),
                    "prompt": literal(config["prompt"], call.lineno),
                    "workspace": {"repo": "local"},
                    "output_schema": schema,
                }
            else:
                output["schema"] = schema
            declaration["outputs"] = {
                native: {"type": "AgentSession" if agent_step else "CommandResult"},
                port: output,
            }
        if binding is not None:
            names[binding] = name, port
        nodes[name] = declaration
        if declaration["kind"] != "subgraph":
            pending[name] = config

    predecessors: dict[str, _Predecessors] = {name: {} for name in nodes}
    for name, config in pending.items():
        declaration = nodes[name]
        inputs = config["inputs"]
        declaration["inputs"], input_schemas = _bind_inputs(
            name, inputs, names, imports, schemas, predecessors[name], prefix
        )
        if declaration["kind"] == "command" and "op" in config:
            declaration["config"] = _transform_config(
                config, input_schemas, schemas[name], name, prefix
            )
        if declaration["kind"] == "branch":
            declaration["config"] = _branch_config(
                config, names, inputs.lineno, body=definitions is None
            )
            _bind_branch_targets(name, inputs.lineno, nodes, predecessors)
    _check_cycles(predecessors, prefix)
    return nodes, names, schemas
