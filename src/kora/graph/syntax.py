import ast
import tokenize
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import Enum
from io import StringIO
from itertools import chain, pairwise
from typing import Literal, TypeGuard, cast

from pydantic import TypeAdapter, ValidationError

from kora import harness
from kora.graph.authoring import (
    ApprovalBindings,
    Case,
    Export,
    Input,
    Review,
    Rotation,
    RotationTarget,
    StructuredOutput,
    VcsRef,
)
from kora.graph.choices import (
    CHOICE_NAMES,
    ApprovalChannel,
    ApprovalTarget,
    CheckRule,
    MediaMode,
    OnExpiry,
    Runtime,
    Vcs,
)
from kora.graph.constructors import (
    CONFIG_NAMES,
    choice,
    config_fields,
    operation,
    schema_object,
    workspace_options,
)
from kora.graph.pydantic_schema import (
    SUPPORTED_PYDANTIC_IMPORTS,
    SUPPORTED_TYPING_IMPORTS,
    ModelSpec,
    lower_ast_model,
    parse_model_classes,
)
from kora.graph.source import SOURCE_LABEL, SourceRefusal, literal
from kora.harness import Harness
from kora.ir.agent_workspace import (
    HarnessOptions,
    command_argv,
    local_options,
    pinned_workspace,
    project_name,
    trusted_command_report_schema,
    valid_tool_setting,
)
from kora.ir.checked_review import ANSWER_SCHEMA, QUOTE, RULE, SOURCE, valid_params
from kora.ir.contracts import SCHEMA_DIALECT, permits_parameter_object
from kora.ir.fan_out import list_command, lower_fan_out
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
from kora.ir.json import JsonObject, JsonValue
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
    list_schema,
    project_hint,
    projected_schema,
    target_groups,
)
from kora.ir.personal_extensions import EXTENSIONS
from kora.ir.review import ReviewRule
from kora.ir.scalars import Duration, Expression, HarnessName, NodeId
from kora.ir.structured_output import same_descriptor
from kora.ir.topology import BranchNode, FanOutNode
from kora.ir.topology import Rotation as RotationSpec
from kora.ir.transforms import InvalidTransform, path_text
from kora.policy import Retry, RetryOn, TriggerRule

MAX_TOKENS = 1024
PREFLIGHT_LIMIT_HINT = (
    f"Keep the whole file within {MAX_TOKENS:,} tokens. Replace verbose Schema "
    "declarations in params and output_schema with Pydantic "
    "BaseModel subclasses. Punctuation and literals count as tokens. Comments "
    "and blank lines do not."
)
MAX_NESTING = 16
OPENERS = {"(": ")", "[": "]", "{": "}"}
CLOSERS = frozenset(OPENERS.values())
RESERVED_NAMES = frozenset({"approval", "graph", "node", "__debug__"})
PERSONAL_HELPERS = frozenset({"branch", "optional", "select", "subgraph"})
REFERENCE_NAMES = frozenset({"PARAMS", "FAIL_ATTEMPT"})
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
    input_order: tuple[str, ...]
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
    workspace_config: JsonObject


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
    assessment: ReviewRule | None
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
            hint = None
            if unknown_code == "DSL011":
                names = ", ".join(sorted(required.union(optional)))
                hint = f"Supported keywords: {names}."
                if name == "trust_repo_config" and is_node_call(call, "agent"):
                    hint = (
                        "Omit trust_repo_config here. Only agents with a VcsRef "
                        "output require trust_repo_config=False. " + hint
                    )
            raise SourceRefusal(
                "This declaration has an unsupported keyword.",
                keyword.lineno,
                unknown_code,
                hint=hint,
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
                *EXTENSIONS,
                "human_input",
                "check",
                "subgraph",
                "fan_out",
                "rank",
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


def node_call(value: ast.Call, kind: str, line: int) -> ast.Call:
    if is_node_call(value, kind):
        return value
    raise SourceRefusal(f"Use node.{kind}(...) with one positional node ID.", line)


_INPUT_HINT = "Pass inputs as a nonempty list of Input(name, source) objects."


def _input_sources(inputs: ast.expr) -> dict[str, ast.expr]:
    if not isinstance(inputs, ast.List) or not inputs.elts:
        raise SourceRefusal(
            "Declare named inputs.", inputs.lineno, "DSL003", hint=_INPUT_HINT
        )
    sources: dict[str, ast.expr] = {}
    for item in inputs.elts:
        config = config_fields(item, Input)
        name = ir_literal(config["name"], NODE_ID)
        if name in sources:
            raise SourceRefusal(
                "Declare each input once.", config["name"].lineno, "DSL003"
            )
        sources[name] = config["source"]
    return sources


def _input_fields(
    call: ast.Call, required: set[str], *, missing_code: str = "DSL016"
) -> tuple[dict[str, ast.expr], dict[str, ast.expr]]:
    config = fields(call, required, missing_code=missing_code, optional=("inputs",))
    if "inputs" not in config:
        raise SourceRefusal(
            "Declare named inputs.", call.lineno, "DSL003", hint=_INPUT_HINT
        )
    return config, _input_sources(config["inputs"])


def _structured_output_name(outputs: ast.expr) -> ast.expr | None:
    if isinstance(outputs, ast.List) and len(outputs.elts) == 1:
        return config_fields(outputs.elts[0], StructuredOutput, "DSL016")["name"]
    return None


def _declares_structured_output(outputs: ast.expr, name: str) -> bool:
    key = _structured_output_name(outputs)
    return key is not None and literal(key, key.lineno) == name


def _change_outputs(outputs: ast.expr, *, allow_summary: bool) -> set[str]:
    if not isinstance(outputs, ast.List):
        raise SourceRefusal("Declare outputs in a list.", outputs.lineno, "DSL003")
    ports: set[str] = set()
    for item in outputs.elts:
        if (
            allow_summary
            and isinstance(item, ast.Call)
            and is_name(item.func, "StructuredOutput")
        ):
            kind, expected = StructuredOutput, "summary"
        else:
            kind, expected = VcsRef, "change"
        key = config_fields(item, kind)["name"]
        if literal(key, key.lineno) != expected:
            raise SourceRefusal(
                f'Declare {kind.__name__}("{expected}") here.', item.lineno, "DSL003"
            )
        if expected in ports:
            raise SourceRefusal("Use each output name once.", key.lineno, "DSL003")
        ports.add(expected)
    if "change" not in ports:
        raise SourceRefusal(
            'Declare the agent change with VcsRef("change").', outputs.lineno, "DSL003"
        )
    return ports


def agent(
    call: ast.Call,
    config: dict[str, ast.expr],
    *,
    commit_reference: bool,
    selected: str | None = None,
) -> Agent:
    if commit_reference:
        _change_outputs(config["outputs"], allow_summary=False)
        _fixed_choice(config["harness"], Harness.CLAUDE)
        trust = config["trust_repo_config"]
        if not isinstance(trust, ast.Constant) or trust.value is not False:
            raise SourceRefusal("Set trust_repo_config to False.", trust.lineno)
    elif "outputs" in config and not _declares_structured_output(
        config["outputs"], "summary"
    ):
        raise SourceRefusal(
            'Declare the agent summary with outputs=[StructuredOutput("summary")].',
            config["outputs"].lineno,
        )
    return Agent(
        ir_literal(call.args[0], NODE_ID),
        ir_value(
            selected or choice(config["harness"], Harness),
            HARNESS_NAME,
            config["harness"].lineno,
        ),
        literal(config["prompt"], call.lineno),
        call.lineno,
    )


def schema_argument(
    schema: ast.expr, models: Mapping[str, ModelSpec], *, include_dialect: bool
) -> JsonObject:
    if isinstance(schema, ast.Name):
        if schema.id in models:
            return lower_ast_model(
                schema.id, models, line=schema.lineno, include_dialect=include_dialect
            )
        raise SourceRefusal("Declare a Schema or BaseModel subclass.", schema.lineno)
    if (
        isinstance(schema, ast.Call)
        and isinstance(schema.func, ast.Name)
        and schema.func.id in models
    ):
        raise SourceRefusal(
            "Pass a BaseModel subclass, not an instance.", schema.lineno
        )
    result = schema_object(schema)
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
    config = fields(call, {"cmd", "inputs", "outputs", "output_file"})
    cmd = config["cmd"]
    if (
        not isinstance(cmd, ast.List)
        or tuple(literal(item, item.lineno) for item in cmd.elts) != FEEDBACK_COMMAND
    ):
        raise SourceRefusal(
            "The report step cannot run arbitrary commands.",
            cmd.lineno,
            hint=(
                "Use the installed feedback_report command. In Personal, use "
                "node.step with a pinned Python module for a custom check."
            ),
        )
    fixed_value(config["output_file"], REPORT_FILE)
    outputs = config["outputs"]
    if not _declares_structured_output(outputs, "report"):
        raise SourceRefusal("Declare the report as StructuredOutput.", outputs.lineno)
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
    if value.attr != output and not (output == "summary" and value.attr == "port"):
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
    refs = _input_sources(inputs)
    if refs.keys() == {"data", "left", "right"} and is_name(refs["data"], "PARAMS"):
        agents = {item.binding: item.agent.name for item in producers}
        paths = {
            key: agents[_output_binding(value, agents, "summary")]
            for key, value in refs.items()
            if key != "data"
        }
        if len(set(paths.values())) == 2:
            return ReportTarget(name, tuple(paths.items()))
    raise SourceRefusal(
        "Bind data to PARAMS and left and right to distinct agent summaries.",
        inputs.lineno,
        "DSL003",
    )


def feedback_report(
    statement: ast.stmt, reserved_names: frozenset[str], producer: ParameterAgent
) -> Report:
    target, name, inputs = report_call(statement, reserved_names, (producer,))
    refs = _input_sources(inputs)
    if len(refs) == 2:
        mode = next((mode for mode in ReportMode if mode.value in refs), None)
        if mode is None:
            raise SourceRefusal("Name the report input.", inputs.lineno, "DSL003")
        if "data" in refs and is_name(refs["data"], "PARAMS"):
            _output_binding(refs[mode.value], (producer.binding,), "summary")
            return Report(target, mode, name, statement.lineno)
    raise SourceRefusal(
        "Bind data to PARAMS and the report input to the agent summary.",
        inputs.lineno,
        "DSL003",
    )


def _statement_call(statement: ast.stmt, name: str) -> ast.Call | None:
    if (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and is_name(statement.value.func, name)
    ):
        return statement.value
    return None


def branch_statement(
    statement: ast.stmt, reports: tuple[Report, ...], binding: str, producer: Agent
) -> ReportBranch:
    call = _statement_call(statement, "branch")
    if call is None or len(call.args) != 1:
        raise SourceRefusal(
            "Declare a branch with one positional node ID.", statement.lineno
        )
    targets, inputs = _input_fields(call, {"when", "then", "otherwise"})
    name = ir_literal(call.args[0], NODE_ID)
    if name in {producer.name, *(report.name for report in reports)}:
        raise SourceRefusal("Node IDs must be distinct.", call.lineno, "DSL002")
    if len(inputs) != 1:
        raise SourceRefusal(
            "Declare one named branch input.", targets["inputs"].lineno, "DSL003"
        )
    key, value = next(iter(inputs.items()))
    _output_binding(value, (binding,), "summary")
    paths = {report.binding: report.name for report in reports}
    then, otherwise = targets["then"], targets["otherwise"]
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
        key,
        ir_literal(targets["when"], EXPRESSION),
        paths[then.id],
        paths[otherwise.id],
    )


_WORKSPACE_FIELDS = (
    "repo",
    "rev",
    "images",
    "skills",
    "mcp",
    "media",
    "media_mode",
    "media_provider",
    "required_mcp",
)


def _workspace_config(config: dict[str, ast.expr]) -> JsonObject:
    fields = {key: config[key] for key in _WORKSPACE_FIELDS if key in config}
    mode = fields.pop("media_mode", None)
    options = workspace_options(fields) if fields else {}
    if mode is not None:
        options["media_mode"] = choice(mode, MediaMode, "DSL003")
    if mode is not None or "media_provider" in fields:
        if "repo" in options or "rev" in options or not local_options(options):
            raise SourceRefusal(
                "Choose one scratch video without other attachments. Frames require "
                "no MCP or provider. Native requires media_provider and mcp=True.",
                (mode or fields["media_provider"]).lineno,
                "DSL003",
            )
    if "repo" not in options and "rev" not in options:
        if not local_options(options):
            raise SourceRefusal(
                "Use safe relative local files and enable MCP for required servers.",
                next(iter(fields.values())).lineno,
            )
        present = {key: value for key, value in options.items() if value}
        return {"workspace": {"repo": "local"}, **present}
    options["workspace"] = {
        "repo": options.pop("repo", None),
        "rev": options.pop("rev", None),
    }
    if pinned_workspace(options) is None:
        raise SourceRefusal(
            "Use a project name, a lowercase Git commit ID or safe ref, up to four "
            "relative image paths, up to 16 relative SKILL.md paths and a "
            "boolean mcp flag.",
            next(iter(fields.values())).lineno,
        )
    return options


_HARNESS_NAMES = frozenset({"Codex", "Claude", "Pi"})
_HARNESS_CONSTANTS = {
    "LOW": harness.LOW,
    "MEDIUM": harness.MEDIUM,
    "HIGH": harness.HIGH,
    "XHIGH": harness.XHIGH,
    "GPT_6_SOL": harness.GPT_6_SOL,
    "GPT_5_4": harness.GPT_5_4,
    "CLAUDE_SONNET_5_5": harness.CLAUDE_SONNET_5_5,
}


def local_harness(value: ast.expr) -> tuple[str, JsonObject]:
    if not isinstance(value, ast.Call):
        return choice(value, Harness), {}
    if isinstance(value.func, ast.Name):
        name = value.func.id
    elif isinstance(value.func, ast.Attribute) and is_name(value.func.value, "harness"):
        name = value.func.attr
    else:
        name = ""
    if value.args or name not in _HARNESS_NAMES:
        raise SourceRefusal(
            "Use Codex(), Claude() or Pi() with keywords.",
            value.lineno,
        )
    options: JsonObject = {}
    for key, item in fields(
        value,
        set(),
        optional=("model", "effort", "temperature", "disabled_features", "tools"),
    ).items():
        if key == "tools":
            if not isinstance(item, ast.Constant) or not isinstance(item.value, bool):
                raise SourceRefusal("Use True or False for tools.", item.lineno)
            options[key] = item.value
        elif (
            key == "disabled_features"
            and isinstance(item, ast.List)
            and name == "Codex"
        ):
            options[key] = [literal(feature, feature.lineno) for feature in item.elts]
        elif (
            isinstance(item, ast.Attribute)
            and is_name(item.value, "harness")
            and item.attr in _HARNESS_CONSTANTS
        ):
            options[key] = _HARNESS_CONSTANTS[item.attr]
        elif isinstance(item, ast.Name) and item.id in _HARNESS_CONSTANTS:
            options[key] = _HARNESS_CONSTANTS[item.id]
        elif (
            isinstance(item, ast.Constant)
            and isinstance(item.value, str | int | float)
            and not isinstance(item.value, bool)
        ):
            options[key] = item.value
        else:
            raise SourceRefusal(
                "Use literal harness settings or harness constants.", item.lineno
            )
    try:
        parsed = HarnessOptions.model_validate(options)
    except ValidationError:
        raise SourceRefusal(
            "Use a model ID, low/medium/high/xhigh effort and temperature 0 to 2.",
            value.lineno,
        ) from None
    return name.lower(), parsed.model_dump(mode="json")


def _agent_options(
    config: dict[str, ast.expr], name: str, settings: JsonObject
) -> JsonObject:
    options = {**_workspace_config(config), **settings}
    if not valid_tool_setting({"harness": name, **options}):
        raise SourceRefusal(
            "Use tools=False on scratch Codex or Pi with text, images or frames. "
            "Name the Pi model without a provider prefix.",
            config["harness"].lineno,
            "DSL003",
        )
    return options


def parameter_agent(
    statement: ast.stmt,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
) -> ParameterAgent:
    binding, source = assignment(statement, reserved_names)
    call = node_call(source, "agent", source.lineno)
    config = fields(
        call,
        {"harness", "prompt", "inputs", "output_schema"},
        optional=("outputs", *_WORKSPACE_FIELDS),
    )
    name, options = local_harness(config["harness"])
    inputs = config["inputs"]
    refs = _input_sources(inputs)
    if not (refs.keys() == {"data"} and is_name(refs["data"], "PARAMS")):
        raise SourceRefusal(
            "Bind input 'data' to PARAMS.",
            inputs.lineno,
            "DSL003",
            hint='Use inputs=[Input("data", PARAMS)].',
        )
    output_schema = schema_argument(
        config["output_schema"], models, include_dialect=True
    )
    return ParameterAgent(
        binding,
        agent(call, config, commit_reference=False, selected=name),
        output_schema,
        _agent_options(config, name, options),
    )


def checked_step(
    function: ast.FunctionDef,
    reserved: frozenset[str],
    initial: ParameterAgent,
    params: JsonObject,
) -> InboxStep:
    if not valid_params(params):
        raise SourceRefusal(
            "Use one required message string for a quote check.",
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
        (args["source"], SOURCE),
        (args["quote"], QUOTE),
    ):
        if literal(value, value.lineno) != expected:
            raise SourceRefusal(
                f"Use {expected} for this quote check.", value.lineno, "DSL003"
            )
    if choice(args["rule"], CheckRule, "DSL003") != RULE:
        raise SourceRefusal(
            "Use CheckRule.QUOTE_IN_INPUT for this quote check.",
            args["rule"].lineno,
            "DSL003",
        )
    inputs = args["inputs"]
    refs = _input_sources(inputs)
    if refs.keys() != {"data", "answer"} or not is_name(refs["data"], "PARAMS"):
        raise SourceRefusal(
            "Bind data to PARAMS and answer to classify's summary.",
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


def _review_rule(options: dict[str, ast.expr]) -> ReviewRule | None:
    value = options.get("review")
    if value is None:
        return None
    try:
        return ReviewRule.model_validate(
            {
                "kind": "field_equals.v1",
                **workspace_options(config_fields(value, Review)),
            }
        )
    except ValidationError:
        raise SourceRefusal(
            "Use distinct non-sensitive outcomes for the baseline, refusals and "
            "critical errors. Supply a printable criterion of 1 to 512 characters "
            "or omit it.",
            value.lineno,
            "DSL003",
        ) from None


def parameter_graph(
    function: ast.FunctionDef,
    decorator: ast.Call,
    reserved_names: frozenset[str],
    models: Mapping[str, ModelSpec],
    *,
    branching: bool,
) -> ParameterGraph:
    if branching and len(function.body) > 4:
        for statement, following in pairwise(function.body):
            if _statement_call(statement, "branch") is not None:
                raise SourceRefusal(
                    "No statements are allowed after branch(...). Branch targets "
                    "must be terminal steps.",
                    following.lineno,
                )
    graph = fields(
        decorator, {"namespace", "runtime"}, "DSL016", optional=("params", "review")
    )
    _fixed_choice(graph["runtime"], Runtime.LOCAL)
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
    elif len(function.body) == 3:
        sibling = parameter_agent(function.body[1], reserved_names | {binding}, models)
        if sibling.agent.name == producer.name:
            raise SourceRefusal(
                "Node IDs must be distinct.", sibling.agent.line, "DSL002"
            )
        agents = (initial, sibling)
        join = joined_report(last, reserved_names, agents)
    else:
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
        _review_rule(graph),
        checked,
    )


def _change_binding(
    inputs: dict[str, ast.expr], agents: Collection[str], line: int
) -> str:
    if inputs.keys() != {"change"}:
        raise SourceRefusal("Bind exactly one change input.", line, "DSL003")
    return _output_binding(inputs["change"], agents, "change")


def command(call: ast.Call, agent_binding: str | None) -> Command:
    if agent_binding is None:
        arguments = fields(call, {"cmd"})["cmd"]
    else:
        config, inputs = _input_fields(
            call, {"cmd", "workspace"}, missing_code="DSL003"
        )
        _change_binding(inputs, (agent_binding,), config["inputs"].lineno)
        _output_binding(config["workspace"], (agent_binding,), "change")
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
                allow_change_operand=agent_binding is not None and index > 0,
            )
            for index, item in enumerate(arguments.elts)
        ),
        call.lineno,
    )


def control_edge(statement: ast.stmt, agent_binding: str, command_binding: str) -> None:
    match statement:
        case ast.Expr(
            value=ast.Call(
                func=ast.Attribute(value=ast.Name(id=target), attr="after"),
                args=[ast.Name(id=source)],
                keywords=[],
            )
        ):
            if target != command_binding or source != agent_binding:
                raise SourceRefusal(
                    "Connect the agent and command through their declared "
                    "local bindings.",
                    statement.lineno,
                    "DSL003",
                )
        case _:
            raise SourceRefusal(
                "Declare one agent-to-command edge with command.after(agent).",
                statement.lineno,
            )


def _approval_call(statement: ast.stmt) -> ast.Call:
    call = _statement_call(statement, "approval")
    if call is None or len(call.args) != 1:
        raise SourceRefusal(
            "Declare an approval with one positional node ID.", statement.lineno
        )
    return call


def approval(
    statement: ast.stmt, command_binding: str, agent_binding: str | None
) -> Approval:
    call = _approval_call(statement)
    required = {"channel", "timeout", "on_expiry"}
    if agent_binding is not None:
        required.add("binds")
    config, inputs = _input_fields(call, required)
    _fixed_choice(config["channel"], ApprovalChannel.CLI)
    _fixed_choice(config["on_expiry"], OnExpiry.FAIL)
    if agent_binding is None:
        if len(inputs) != 1:
            raise SourceRefusal(
                "Bind one approval input to the command.",
                config["inputs"].lineno,
                "DSL003",
            )
        input_name = next(iter(inputs))
    else:
        if inputs.keys() != {"change", "gate"}:
            raise SourceRefusal(
                "Bind the approval change and gate.", config["inputs"].lineno, "DSL003"
            )
        _output_binding(inputs["change"], (agent_binding,), "change")
        input_name = "gate"
        fixed_value(config["timeout"], "1h")
        approval_binds(config["binds"])
    if not is_name(inputs[input_name], command_binding):
        raise SourceRefusal(
            "Bind the approval input to the declared command.",
            inputs[input_name].lineno,
            "DSL003",
        )
    return Approval(
        ir_literal(call.args[0], NODE_ID),
        ir_literal(config["timeout"], DURATION),
        input_name,
        tuple(inputs),
        call.lineno,
    )


def approval_binds(value: ast.expr) -> None:
    bindings = config_fields(value, ApprovalBindings)
    vcs_ref = bindings["vcs_ref"]
    gates = bindings["gate_digests"]
    choice(vcs_ref, ApprovalTarget, "DSL003", allowed=(ApprovalTarget.CHANGE,))
    if (
        isinstance(gates, ast.List)
        and len(gates.elts) == 1
        and literal(gates.elts[0], gates.lineno) == "inputs.gate"
    ):
        return
    raise SourceRefusal(
        "Bind the approval to its declared change and gate inputs.",
        value.lineno,
        "DSL003",
    )


def _fixed_choice(value: ast.expr, expected: Enum) -> None:
    choice(value, type(expected), allowed=(expected,))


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
        {"harness", "prompt", "outputs", "trust_repo_config"},
        optional=("inputs", "output_schema"),
    )
    _fixed_choice(config["harness"], Harness.CLAUDE)
    trust = config["trust_repo_config"]
    if not isinstance(trust, ast.Constant) or trust.value is not False:
        raise SourceRefusal("Set trust_repo_config to False.", trust.lineno)
    outputs = _change_outputs(config["outputs"], allow_summary=True)
    output_schema: JsonObject | None = None
    if "summary" in outputs:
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
    uses_params = "inputs" in config
    if uses_params:
        inputs = config["inputs"]
        refs = _input_sources(inputs)
        if refs.keys() != {"data"} or not is_name(refs["data"], "PARAMS"):
            raise SourceRefusal(
                "Bind candidate inputs data to PARAMS.", inputs.lineno, "DSL003"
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
    call = node_call(source, "command", statement.lineno)
    config, inputs = _input_fields(call, {"cmd", "workspace", "outputs", "output_file"})
    candidate_binding = _change_binding(inputs, agents, config["inputs"].lineno)
    workspace = config["workspace"]
    if _output_binding(workspace, agents, "change") != candidate_binding:
        raise SourceRefusal(
            "Bind workspace and change to the same candidate's .change output.",
            workspace.lineno,
            "DSL003",
        )
    outputs = config["outputs"]
    if not _declares_structured_output(outputs, "report"):
        raise SourceRefusal(
            "Declare the benchmark report as StructuredOutput.", outputs.lineno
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
    call = node_call(source, "command", statement.lineno)
    config, inputs = _input_fields(call, {"cmd", "outputs", "output_file"})
    outputs = config["outputs"]
    if not _declares_structured_output(outputs, "winner"):
        raise SourceRefusal(
            "Declare the selector winner as StructuredOutput.", outputs.lineno
        )
    output_file = literal(config["output_file"], config["output_file"].lineno)
    if not output_file.strip():
        raise SourceRefusal(
            "Declare a nonempty selector output_file.", config["output_file"].lineno
        )
    resolved: list[tuple[str, str, str, str]] = []
    seen_changes: set[str] = set()
    seen_reports: set[str] = set()
    seen_gates: set[str] = set()
    for key, value in inputs.items():
        type_name, from_node, out_name = _bound_output_ref(
            value, agents, benchmarks, None
        )
        if type_name == "VcsRef":
            if from_node in seen_changes:
                raise SourceRefusal(
                    "Bind each candidate change once.", value.lineno, "DSL003"
                )
            seen_changes.add(from_node)
        elif type_name == "StructuredOutput":
            if from_node in seen_reports:
                raise SourceRefusal(
                    "Bind each benchmark report once.", value.lineno, "DSL003"
                )
            seen_reports.add(from_node)
        else:
            if from_node in seen_gates:
                raise SourceRefusal(
                    "Bind each benchmark result once.", value.lineno, "DSL003"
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
            config["inputs"].lineno,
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
    call = _approval_call(statement)
    config, inputs = _input_fields(
        call, {"channel", "timeout", "on_expiry", "binds", "draft"}
    )
    _fixed_choice(config["channel"], ApprovalChannel.VCS)
    _fixed_choice(config["on_expiry"], OnExpiry.FAIL)
    draft = config["draft"]
    if not isinstance(draft, ast.Constant) or draft.value is not True:
        raise SourceRefusal("Set draft=True for VCS approval.", draft.lineno)
    resolved: list[tuple[str, str, str, str]] = []
    seen_changes: set[str] = set()
    seen_gates: set[str] = set()
    expected_gate_paths: set[str] = {"inputs.gate"}
    has_winner = False
    has_gate = False
    for key, value in inputs.items():
        if key == "gate":
            if not is_name(value, selector.binding):
                producer = value.value if isinstance(value, ast.Attribute) else value
                if isinstance(producer, ast.Name):
                    _require_producer(
                        producer, {*agents, *benchmarks, selector.binding}
                    )
                raise SourceRefusal(
                    "Bind gate to the selector variable without an attribute.",
                    value.lineno,
                    "DSL003",
                )
            resolved.append((key, "CommandResult", selector.name, "result"))
            has_gate = True
            continue
        type_name, from_node, out_name = _bound_output_ref(
            value, agents, benchmarks, selector
        )
        if key == "winner":
            if (
                type_name != "StructuredOutput"
                or from_node != selector.name
                or out_name != "winner"
            ):
                raise SourceRefusal(
                    "Bind winner to the selector winner output.",
                    value.lineno,
                    "DSL003",
                )
            has_winner = True
        elif type_name == "VcsRef":
            if from_node in seen_changes:
                raise SourceRefusal(
                    "Bind each candidate change once.", value.lineno, "DSL003"
                )
            seen_changes.add(from_node)
        elif type_name == "CommandResult" and from_node != selector.name:
            if from_node in seen_gates:
                raise SourceRefusal(
                    "Bind each benchmark result once.", value.lineno, "DSL003"
                )
            seen_gates.add(from_node)
            expected_gate_paths.add(f"inputs.{key}")
        else:
            raise SourceRefusal(
                "Unsupported approval input binding.", value.lineno, "DSL003"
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
            config["inputs"].lineno,
            "DSL003",
        )
    binds = config["binds"]
    bind_map = config_fields(binds, ApprovalBindings)
    vcs_ref = bind_map["vcs_ref"]
    gate_digests = bind_map["gate_digests"]
    choice(vcs_ref, ApprovalTarget, "DSL003", allowed=(ApprovalTarget.WINNER_CHANGE,))
    if not isinstance(gate_digests, ast.List):
        raise SourceRefusal(
            "List every gate in gate_digests.",
            gate_digests.lineno,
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
    _fixed_choice(config["runtime"], Runtime.LOCAL)
    _fixed_choice(config["vcs"], Vcs.GIT)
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


def _model_type_uses(module: ast.Module) -> set[ast.AST]:
    uses: set[ast.AST] = set()
    for part in ast.walk(module):
        if isinstance(part, ast.AnnAssign):
            uses.update(ast.walk(part.annotation))
        elif isinstance(part, ast.keyword) and part.arg in {"params", "output_schema"}:
            uses.add(part.value)
    return uses


def graph_function(
    module: ast.Module,
) -> tuple[ast.FunctionDef, frozenset[str], dict[str, ModelSpec], frozenset[str]]:
    declarations = (
        CONFIG_NAMES
        | CHOICE_NAMES
        | REFERENCE_NAMES
        | PERSONAL_HELPERS
        | {"approval", "graph", "node"}
    )
    policies = frozenset({"Retry", "RetryOn", "TriggerRule"})
    allowed = {
        "kora": frozenset({"Graph", "harness"}),
        "kora.graph": (declarations - policies) | {"Graph"},
        "kora.harness": _HARNESS_NAMES | _HARNESS_CONSTANTS.keys() | {"Harness"},
        "kora.policy": policies,
        "pydantic": SUPPORTED_PYDANTIC_IMPORTS,
        "typing": SUPPORTED_TYPING_IMPORTS,
    }
    import_hint = "Import graph declarations with 'from kora.graph import graph, node'."
    imported: dict[str, frozenset[str]] = {}
    imports: frozenset[str] = frozenset()
    for statement in module.body:
        if not isinstance(statement, ast.ImportFrom):
            break
        module_name = statement.module or ""
        names = frozenset(alias.name for alias in statement.names)
        if statement.level == 0 and module_name not in allowed:
            name = statement.names[0].name[:64]
            raise SourceRefusal(
                f"Unsupported import {name} from {module_name[:64]}.",
                statement.lineno,
                hint=f"Supported graph import modules: {', '.join(sorted(allowed))}.",
            )
        if statement.level == 0:
            unsupported = names - allowed[module_name]
            if unsupported:
                name = min(unsupported)[:64]
                supported = ", ".join(sorted(allowed[module_name]))
                hint = f"Supported imports from {module_name}: {supported}."
                if module_name == "kora" and names <= allowed["kora.graph"]:
                    hint = import_hint
                elif len(hint) > 512:
                    hint = f"Remove {name} from the {module_name} import."
                raise SourceRefusal(
                    f"Unsupported import {name} from {module_name}.",
                    statement.lineno,
                    hint=hint,
                )
        if (
            statement.level != 0
            or any(alias.asname is not None for alias in statement.names)
            or module_name in imported
            or len(names) != len(statement.names)
            or not names.isdisjoint(imports)
        ):
            raise SourceRefusal(
                "Use only the supported unaliased Python graph imports.",
                statement.lineno,
                hint=import_hint,
            )
        imported[module_name] = names
        if module_name not in {"pydantic", "typing"}:
            imports |= names
    used = imports.intersection(
        part.id
        for part in ast.walk(module)
        if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load)
    )
    if (
        "node" not in imports
        or imports.isdisjoint({"graph", "Graph"})
        or (
            "approval" in used
            and (
                used & PERSONAL_HELPERS
                or used.isdisjoint({"StructuredOutput", "VcsRef"})
            )
        )
    ):
        raise SourceRefusal(
            "Use only the supported unaliased Python graph imports.",
            module.body[0].lineno if module.body else None,
            hint=import_hint,
        )
    model_names = {stmt.name for stmt in module.body if isinstance(stmt, ast.ClassDef)}
    type_uses = _model_type_uses(module)
    for part in ast.walk(module):
        if (
            isinstance(part, ast.Call)
            and isinstance(part.func, ast.Name)
            and part.func.id in CONFIG_NAMES
        ):
            symbol = part.func
        elif (
            isinstance(part, ast.FunctionDef)
            and isinstance(part.returns, ast.Name)
            and part.returns.id == "Export"
        ):
            symbol = part.returns
        elif (
            isinstance(part, ast.Name)
            and isinstance(part.ctx, ast.Load)
            and (
                part.id in CHOICE_NAMES
                or part.id in REFERENCE_NAMES
                or part.id == "harness"
                or part.id in _HARNESS_NAMES
                or part.id in _HARNESS_CONSTANTS
            )
            and not (part.id in model_names and part in type_uses)
        ):
            symbol = part
        else:
            continue
        if symbol.id not in imports:
            owner = next(name for name, names in allowed.items() if symbol.id in names)
            raise SourceRefusal(
                f"Import {symbol.id} from {owner} before using it.", symbol.lineno
            )
    body_statements = module.body[len(imported) :]
    if not body_statements:
        raise SourceRefusal("Declare one graph function after the imports.")
    trailing = body_statements[-1]
    if not isinstance(trailing, ast.FunctionDef):
        raise SourceRefusal("Declare one synchronous graph function.", trailing.lineno)
    model_statements = body_statements[:-1]
    if "subgraph" in used:
        model_statements = [
            statement
            for statement in model_statements
            if not isinstance(statement, ast.FunctionDef)
        ]
    pydantic_names = imported.get("pydantic", frozenset())
    typing_names = imported.get("typing", frozenset())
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
    reserved_names = RESERVED_NAMES | imports | pydantic_names | typing_names
    if "approval" not in used:
        reserved_names |= {"StructuredOutput"}
    models = parse_model_classes(
        model_statements,
        reserved_names=reserved_names,
        pydantic_names=pydantic_names,
        typing_names=typing_names,
    )
    return trailing, used, models, reserved_names | frozenset(models)


def _checked_graph(body: list[ast.stmt]) -> bool:
    return (
        len(body) == 3
        and isinstance(body[1], ast.Assign)
        and is_node_call(body[1].value, "check")
    )


def _fixed_graph(
    function: ast.FunctionDef, *, branching: bool, branch_imported: bool
) -> bool:
    body = function.body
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
    if branching and len(body) > 3:
        tail = body[3:]
        if any(isinstance(stmt, ast.Assign) for stmt in tail):
            return False
        branches = [call for stmt in tail if (call := _statement_call(stmt, "branch"))]
        if len(branches) != 1 or any(
            key.arg in {"cases", "default"} for key in branches[0].keywords
        ):
            return False
        body = body[:3]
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
        if "workspace" in config or "profile" in config or "timeout_seconds" in config:
            return False
        if is_node_call(call, "command") and "cmd" in config:
            inputs = config.get("inputs")
            if inputs is None:
                return False
            keys = _input_sources(inputs).keys()
            if keys == {"data", "left", "right"}:
                roles.append("comparison")
            elif any(keys == {"data", mode.value} for mode in ReportMode):
                roles.append("report")
            else:
                return False
        elif is_node_call(call, "agent"):
            if (
                "trigger_rule" in config
                or "outputs" not in config
                or "inputs" not in config
                or not _declares_structured_output(config["outputs"], "summary")
            ):
                return False
            refs = _input_sources(config["inputs"])
            if not (refs.keys() == {"data"} and is_name(refs["data"], "PARAMS")):
                return False
            roles.append("agent")
        else:
            return False
    if roles == ["agent", "report", "report"] and branch_imported:
        if len(function.body) == 3:
            raise SourceRefusal(
                "Declare one agent, two terminal commands and a final branch(...).",
                function.lineno,
            )
        return branching
    return not branching and roles in (
        ["agent", "report"],
        ["agent", "agent", "comparison"],
    )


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
    function, used, models, reserved_names = graph_function(module)
    branching = "branch" in used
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
        or not isinstance(decorator.func, ast.Name)
        or decorator.func.id not in {"graph", "Graph"} & used
        or decorator.args
    ):
        raise SourceRefusal(
            "Use the graph decorator with explicit keyword arguments.", decorator.lineno
        )
    check_graph_statements(function, branching=branching)
    if "approval" not in used:
        if len(function.body) > MAX_NODES:
            raise SourceRefusal(
                "Declare at most 32 nodes.", function.body[MAX_NODES].lineno
            )
        bodies = [
            item for item in module.body[:-1] if isinstance(item, ast.FunctionDef)
        ]
        if (
            not bodies
            and not any(k.arg == "rotation" for k in decorator.keywords)
            and _fixed_graph(
                function,
                branching=branching,
                branch_imported="branch" in reserved_names,
            )
        ):
            return parameter_graph(
                function, decorator, reserved_names, models, branching=branching
            )
        return _dag(function, decorator, reserved_names, models, used, bodies)
    commit_reference = "VcsRef" in used
    if commit_reference and "StructuredOutput" in used:
        return candidate_graph(function, decorator, reserved_names, models)
    config = fields(decorator, {"namespace", "repo", "rev", "runtime", "vcs"}, "DSL016")
    _fixed_choice(config["runtime"], Runtime.LOCAL)
    _fixed_choice(config["vcs"], Vcs.GIT)
    if len(function.body) < 4:
        raise SourceRefusal(
            "Declare exactly the agent, command, edge and approval statements.",
            function.lineno,
        )
    first, second, edge, last = function.body[:4]
    agent_binding, agent_source = assignment(first, reserved_names)
    agent_call = node_call(agent_source, "agent", first.lineno)
    command_binding, command_source = assignment(second, reserved_names)
    command_call = node_call(command_source, "command", second.lineno)
    if agent_binding == command_binding:
        raise SourceRefusal(
            "Use distinct local bindings for the agent and command.", second.lineno
        )
    required = {"harness", "prompt", "outputs"}
    if commit_reference:
        required.add("trust_repo_config")
    agent_node = agent(
        agent_call, fields(agent_call, required), commit_reference=commit_reference
    )
    change_binding = agent_binding if commit_reference else None
    command_node = command(command_call, change_binding)
    control_edge(edge, agent_binding, command_binding)
    approval_node = approval(last, command_binding, change_binding)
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
    rotation: RotationSpec | None
    assessment: ReviewRule | None


def _port(outputs: ast.expr | None, default: str, reserved: str) -> str:
    if outputs is None:
        return default
    key = _structured_output_name(outputs)
    if isinstance(key, ast.Constant):
        port = ir_literal(key, NODE_ID)
        if port != reserved:
            return port
    raise SourceRefusal(
        f"Declare one literal StructuredOutput port distinct from {reserved}.",
        outputs.lineno,
    )


@dataclass(frozen=True, slots=True)
class _Binding:
    name: str
    output: str | None
    default: str | None
    change: bool = False


def _reference(
    expression: ast.expr,
    names: dict[str, _Binding],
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
    if is_name(value, "PARAMS"):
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
        binding = names[value.value.id]
        if value.attr == "change" and binding.change and len(ref) == 1:
            return {"type": "VcsRef", "from": binding.name, "output": "change"}
        generic_port = value.attr == "port" and binding.default in {
            "summary",
            "output",
            "result",
        }
        if binding.output is None:
            raise SourceRefusal(
                "A branch has no output port.",
                value.lineno,
                "DSL003",
                hint="Bind a structured output from a producer step.",
            )
        if not (generic_port or value.attr == binding.default == binding.output):
            raise SourceRefusal(
                "Unknown output port. Bind the producer's StructuredOutput.",
                value.lineno,
                "DSL003",
                hint=f"Use step.{binding.default} for this output."
                if binding.output == binding.default
                else "Use step.port for a custom output name.",
            )
        ref.update({"from": binding.name, "output": binding.output})
    else:
        raise SourceRefusal(
            "Bind PARAMS or a named producer output.", value.lineno, "DSL003"
        )
    return ref


def _branch_config(
    config: dict[str, ast.expr],
    names: dict[str, _Binding],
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
            if body and is_name(item, "FAIL_ATTEMPT"):
                result.append("$fail_attempt")
                continue
            if not isinstance(item, ast.Name) or item.id not in names:
                raise SourceRefusal(
                    "Use a declared node variable as a branch target.",
                    item.lineno,
                    "DSL003",
                )
            result.append(names[item.id].name)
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
        if not isinstance(values, ast.List) or not values.elts:
            raise SourceRefusal(
                "Supply an ordered list of Case objects.", values.lineno
            )
        for case in values.elts:
            route = config_fields(case, Case, "DSL016")
            cases.append(
                {
                    "when": ir_literal(route["when"], EXPRESSION),
                    "to": targets(route["then"]),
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
    config = config_fields(value, Retry)
    attempts = _attempts(config["max_attempts"])
    entry = config.get("retry_on")
    if entry is None:
        classes: list[JsonValue] = [item.value for item in DEFAULT_RETRY]
    elif isinstance(entry, ast.List):
        classes = []
        for item in entry.elts:
            error = choice(item, RetryOn, "DSL003")
            if error not in RETRYABLE or error in classes:
                raise SourceRefusal(
                    "Use distinct retryable error classes.",
                    item.lineno,
                    "DSL003",
                    hint="List each RetryOn member once in retry_on.",
                )
            classes.append(error)
    else:
        raise SourceRefusal(
            "Use a list of retryable error classes.",
            entry.lineno,
            "DSL003",
            hint="Pass RetryOn members, for example retry_on=[RetryOn.TIMEOUT].",
        )
    return {"max_attempts": attempts, "retry_on": classes}


def _rotation(value: ast.expr | None) -> RotationSpec | None:
    if value is None:
        return None
    options = config_fields(value, Rotation)
    targets = options.pop("targets")
    if not isinstance(targets, ast.List):
        raise SourceRefusal(
            "Supply a literal list of rotation targets.", targets.lineno
        )
    spec = workspace_options(options) if options else {}
    spec["targets"] = [
        workspace_options(config_fields(target, RotationTarget))
        for target in targets.elts
    ]
    try:
        return RotationSpec.model_validate(spec)
    except ValidationError:
        raise SourceRefusal(
            "Use 1 to 64 unique bounded targets and advance or hold.", value.lineno
        ) from None


def _dag(
    function: ast.FunctionDef,
    decorator: ast.Call,
    reserved: frozenset[str],
    models: Mapping[str, ModelSpec],
    imports: frozenset[str],
    bodies: list[ast.FunctionDef],
) -> DagSyntax:
    graph = fields(
        decorator,
        {"namespace", "runtime"},
        "DSL016",
        optional=("params", "review", "rotation"),
    )
    _fixed_choice(graph["runtime"], Runtime.LOCAL)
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
            or (body.returns is not None and not is_name(body.returns, "Export"))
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
        {k: v for k, v in subgraphs.items() if v is not None},
        _rotation(graph.get("rotation")),
        _review_rule(graph),
    )


def _extension_config(
    call: ast.Call, op: str, config: dict[str, ast.expr], schema: JsonObject
) -> JsonObject:
    spec: JsonObject = {"kind": op, "output_schema": schema}
    for key, value in config.items():
        if key in ("inputs", "output_schema", "retry"):
            continue
        if (
            key == "timeout_seconds"
            and isinstance(value, ast.Constant)
            and type(value.value) is int
        ):
            spec[key] = value.value
        elif (
            key == "notify_inbox"
            and isinstance(value, ast.Constant)
            and type(value.value) is bool
        ):
            spec[key] = value.value
        elif (
            key in ("labels", "notify_mentions", "dedup_key")
            and isinstance(value, ast.Constant)
            and value.value is None
        ):
            spec[key] = None
        elif key in ("secrets", "labels", "notify_mentions") and isinstance(
            value, ast.List
        ):
            spec[key] = [literal(item, item.lineno) for item in value.elts]
        else:
            spec[key] = literal(value, call.lineno)
    if op == "step":
        spec.setdefault("secrets", [])
    try:
        return builtin_config(op, list(_input_sources(config["inputs"])), spec)
    except InvalidTransform as error:
        raise SourceRefusal(str(error), call.lineno, "DSL003") from None


def _transform_config(
    source: ast.expr,
    inputs: dict[str, JsonObject],
    schema: JsonObject,
    name: str,
    prefix: tuple[str, ...],
) -> JsonObject:
    op, spec, lines = operation(source)
    if op == "compare":
        if spec["mode"] == "sets" and len(inputs) != 2:
            raise SourceRefusal(
                "CompareSets requires exactly two input ports.",
                source.lineno,
                "DSL003",
                node=name,
            )
        if spec["mode"] == "winner" and len(inputs) < 2:
            raise SourceRefusal(
                "PickWinner requires at least two input ports.",
                source.lineno,
                "DSL003",
                node=name,
            )
    code = "DSL003"
    try:
        command = builtin_config(op, list(inputs), spec)
        code = "IR028"
        check_operation_types(op, spec, inputs, schema)
    except InvalidProjectField as error:
        raise SourceRefusal(
            str(error),
            lines.get(error.field, source.lineno),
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
    names: dict[str, _Binding],
    imports: frozenset[str],
    schemas: Mapping[str, JsonObject],
    predecessors: _Predecessors,
    prefix: tuple[str, ...],
    *,
    publication: bool = False,
) -> tuple[JsonObject, dict[str, JsonObject]]:
    refs: JsonObject = {}
    input_schemas: dict[str, JsonObject] = {}
    for port, value in _input_sources(inputs).items():
        input_path = (*prefix, name, "inputs", port)
        try:
            if (
                publication
                and isinstance(value, ast.Attribute)
                and value.attr == "result"
                and isinstance(value.value, ast.Name)
                and (binding := names.get(value.value.id)) is not None
                and binding.default == "report"
                and binding.output
            ):
                ref: JsonObject = {
                    "type": "StructuredOutput",
                    "from": binding.name,
                    "output": binding.output,
                }
            else:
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


def _command_config(
    call: ast.Call, config: dict[str, ast.expr], models: Mapping[str, ModelSpec]
) -> tuple[JsonObject, JsonObject]:
    if ("cmd" in config) == ("profile" in config):
        raise SourceRefusal(
            "Choose one command profile or literal argument list.", call.lineno
        )
    timeout = config.get("timeout_seconds")
    seconds = 90
    if timeout is not None:
        if (
            not isinstance(timeout, ast.Constant)
            or type(timeout.value) is not int
            or not 1 <= timeout.value <= 1800
        ):
            raise SourceRefusal("Use a timeout from 1 to 1800 seconds.", timeout.lineno)
        seconds = timeout.value
    args: list[JsonValue]
    if "profile" in config or isinstance(config.get("cmd"), ast.Constant):
        name = literal(
            config["profile"] if "profile" in config else config["cmd"], call.lineno
        )
        if not project_name(name):
            raise SourceRefusal("Use a command profile name.", call.lineno)
        args = ["kora-profile", name]
    else:
        args = list(_command_args(config["cmd"], call.lineno))
        try:
            command_argv(args)
            if args[0] in ("kora-profile", "kora-builtin"):
                raise ValueError()
        except ValueError:
            raise SourceRefusal(
                "Use a direct executable and static arguments.", call.lineno
            ) from None
    workspace = config.get("workspace")
    if (
        isinstance(workspace, ast.Tuple)
        and len(workspace.elts) == 2
        and not {"repo", "rev"} & config.keys()
    ):
        config["repo"], config["rev"] = workspace.elts
        del config["workspace"]
    raw: JsonObject = {
        "cmd": args,
        "timeout_seconds": seconds,
        **_workspace_config(config),
    }
    output_schema: JsonObject | None = None
    if "output_file" in config:
        file = literal(config["output_file"], call.lineno)
        if not project_name(file):
            raise SourceRefusal("Use a simple output filename.", call.lineno)
        raw["output_file"] = file
        output_schema = (
            schema_argument(config["output_schema"], models, include_dialect=False)
            if "output_schema" in config
            else {"type": "object"}
        )
    elif "output_schema" in config:
        raise SourceRefusal(
            "Declare an output file for the JSON output schema.", call.lineno
        )
    return raw, trusted_command_report_schema(output_schema)


def _bind_workspace(
    config: dict[str, ast.expr],
    declaration: JsonObject,
    bindings: JsonObject,
    names: dict[str, _Binding],
    imports: frozenset[str],
    nodes: dict[str, JsonObject],
    predecessors: _Predecessors,
) -> None:
    if "destination" in config:
        return
    expression = config.get("workspace")
    if expression is not None:
        ref = _reference(expression, names, imports)
        if ref["type"] != "VcsRef" or bindings.get("change", ref) != ref:
            raise SourceRefusal(
                "Use one matching change workspace and input.", expression.lineno
            )
        bindings["change"] = ref
        predecessors[str(ref["from"])] = expression.lineno, "change"
    change = bindings.get("change")
    raw = declaration.get("config")
    if not isinstance(raw, dict):
        return
    if isinstance(change, dict) and change.get("type") == "VcsRef":
        source = nodes[str(change["from"])]["config"]
        if (
            not isinstance(source, dict)
            or not isinstance(project := source.get("workspace"), dict)
            or "rev" not in project
        ):
            raise SourceRefusal(
                "Use a registered coding agent as the producer.",
                config["inputs"].lineno,
            )
        expected: JsonObject = {"repo": project["repo"], "rev": project["rev"]}
        if raw.get("workspace") not in ({"repo": "local"}, expected):
            raise SourceRefusal(
                "The change must match the workspace.", config["inputs"].lineno
            )
        raw["workspace"] = {**expected, "from_ref": "inputs.change"}
        if not valid_tool_setting(raw):
            raise SourceRefusal(
                "Use tools=False only on steps without a Git workspace.",
                config["inputs"].lineno,
                "DSL003",
            )
    if "timeout_seconds" in raw and pinned_workspace(raw) is None:
        raise SourceRefusal(
            "Use a registered workspace or a change.", config["inputs"].lineno
        )


def _dag_nodes(
    statements: list[ast.stmt],
    reserved: frozenset[str],
    models: Mapping[str, ModelSpec],
    imports: frozenset[str],
    params: JsonObject,
    definitions: dict[str, ast.FunctionDef] | None,
    subgraphs: JsonObject,
    prefix: tuple[str, ...] = ("graph", "nodes"),
) -> tuple[dict[str, JsonObject], dict[str, _Binding], dict[str, JsonObject]]:
    names: dict[str, _Binding] = {}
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
        call = _statement_call(statement, "branch")
        if call is not None:
            binding = None
        else:
            binding, call = assignment(statement, reserved | frozenset(names))
        if len(call.args) != 1:
            raise SourceRefusal("Use one positional node ID.", call.lineno)
        name = ir_literal(call.args[0], NODE_ID)
        if name in nodes:
            raise SourceRefusal("Node IDs must be distinct.", call.lineno, "DSL003")
        port = None
        default_port = None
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
        elif any(
            is_node_call(call, method)
            for method in ("fan_out", "rank", "state_filter", "discover")
        ):
            if definitions is None or not isinstance(call.func, ast.Attribute):
                raise SourceRefusal("Use a list operation at graph scope.", call.lineno)
            method = call.func.attr
            required, optional = {
                "fan_out": (
                    {"items", "body"},
                    (
                        "max_parallel",
                        "max_items",
                        "skip_failures",
                        "state_key",
                        "key",
                        "include_indices",
                        "commit_on",
                    ),
                ),
                "rank": ({"items", "limit"}, ("score", "flatten", "dedup_by")),
                "state_filter": ({"items", "state_key"}, ("key",)),
                "discover": ({"items", "extensions"}, ()),
            }[method]
            config = fields(call, required, optional=optional)
            items = _reference(config.pop("items"), names, imports)
            if (
                items.get("type") != "StructuredOutput"
                or "optional" in items
                or "path" not in items
            ):
                raise SourceRefusal("Select a required array field.", call.lineno)
            port = default_port = "output"
            schemas[name] = list_schema()
            try:
                if method == "fan_out":
                    ref = config.pop("body")
                    if (
                        not isinstance(ref, ast.Name)
                        or ref.id not in definitions
                        or ref.id in subgraphs
                    ):
                        raise SourceRefusal(
                            "Use one distinct @subgraph body per fan out.", call.lineno
                        )
                    body = definitions[ref.id]
                    steps, locals_, _ = _dag_nodes(
                        body.body[:-1],
                        reserved,
                        models,
                        imports,
                        {"type": "object"},
                        None,
                        subgraphs,
                    )
                    last = body.body[-1]
                    if (
                        not isinstance(last, ast.Return)
                        or last.value is None
                        or len(steps) != 1
                    ):
                        raise SourceRefusal(
                            "Return the output of a single mapped step.", call.lineno
                        )
                    export = _reference(
                        config_fields(last.value, Export)["source"], locals_, imports
                    )
                    options = workspace_options(config) if config else {}
                    wrapper = FanOutNode.model_validate(
                        {
                            "kind": "fan_out",
                            "config": {"body": ref.id, "over": "items", **options},
                            "inputs": {
                                "items": {**items, "type": "List[StructuredOutput]"}
                            },
                            "outputs": {
                                "output": {
                                    "type": "List[StructuredOutput]",
                                    "collect": "result",
                                }
                            },
                        }
                    )
                    generated = lower_fan_out(name, wrapper, steps, export)
                    schemas[name] = list_schema(
                        include_indices=wrapper.config.include_indices is True
                    )
                    subgraphs[ref.id] = None
                    if nodes.keys() & generated.keys():
                        raise InvalidTransform(
                            "Generated fan out names must be distinct."
                        )
                    nodes.update(generated)
                else:
                    spec = workspace_options(config)
                    if method in ("state_filter", "discover"):
                        spec.update({"kind": method, "output_schema": schemas[name]})
                    nodes[name] = list_command(method, {"items": items}, spec)
            except (ValidationError, InvalidTransform) as error:
                raise SourceRefusal(
                    "Check the bounded list operation."
                    if isinstance(error, ValidationError)
                    else str(error),
                    call.lineno,
                ) from None
            names[cast(str, binding)] = _Binding(name, port, default_port)
            continue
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
            if not isinstance(last, ast.Return) or last.value is None:
                raise SourceRefusal(
                    "Return one named body output.", last.lineno, "DSL003"
                )
            result = config_fields(last.value, Export)
            default_port = "result"
            port = ir_literal(result["name"], NODE_ID)
            export = _reference(result["source"], locals_, imports)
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
            key.arg in {"profile", "workspace", "repo", "rev", "timeout_seconds"}
            or key.arg == "inputs"
            and "change" in _input_sources(key.value)
            and any(arg.arg == "cmd" for arg in call.keywords)
            for key in call.keywords
        ):
            config = fields(
                call,
                set(),
                optional=(
                    "cmd",
                    "profile",
                    "repo",
                    "rev",
                    "workspace",
                    "timeout_seconds",
                    "inputs",
                    "retry",
                    "output_file",
                    "output_schema",
                    "outputs",
                ),
            )
            command_config, schema = _command_config(call, config, models)
            if "inputs" not in config:
                implicit = ast.parse('[Input("data", PARAMS)]', mode="eval").body
                config["inputs"] = ast.copy_location(implicit, call)
            default_port = "report"
            port = _port(config.get("outputs"), default_port, "result")
            schemas[name] = schema
            declaration.update(
                {
                    "kind": "command",
                    "config": command_config,
                    "outputs": {
                        "result": {"type": "CommandResult"},
                        port: {"type": "StructuredOutput", "schema": schema},
                    },
                }
            )
            if "retry" in config:
                declaration["retry"] = _retry(config["retry"])
        elif is_node_call(call, "command") and any(
            key.arg == "cmd" for key in call.keywords
        ):
            _, _, inputs = report_call(statement, reserved, ())
            config = {"inputs": inputs}
            default_port = port = "report"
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
        elif (
            isinstance(call.func, ast.Attribute)
            and call.func.attr in EXTENSIONS
            and is_node_call(call, call.func.attr)
        ):
            op = call.func.attr
            required = {
                "step": {"sha256", "effect"},
                "wait": {"event", "timeout_seconds"},
                "evaluate": {"sha256"},
                "publish": {"destination"},
            }[op]
            config = fields(
                call,
                required | {"inputs", "output_schema"},
                optional=("secrets", "retry")
                if op == "step"
                else (
                    "mode",
                    "dedup_key",
                    "on_existing",
                    "labels",
                    "notify_inbox",
                    "notify_mentions",
                )
                if op == "publish"
                else (),
            )
            schema = schema_argument(
                config["output_schema"], models, include_dialect=True
            )
            schemas[name] = schema
            port = default_port = "output"
            declaration.update(
                {
                    "kind": "command",
                    "config": _extension_config(call, op, config, schema),
                    "outputs": {
                        "result": {"type": "CommandResult"},
                        port: {"type": "StructuredOutput", "schema": schema},
                    },
                }
            )
            if "retry" in config:
                declaration["retry"] = _retry(config["retry"])
        else:
            agent_step = is_node_call(call, "agent")
            if not agent_step and not (
                is_node_call(call, "transform") or is_node_call(call, "command")
            ):
                raise SourceRefusal(
                    "Declare an agent, transform or imported branch.", call.lineno
                )
            required = (
                {"output_schema"}
                | ({"inputs"} if not agent_step else set[str]())
                | ({"harness", "prompt"} if agent_step else {"op"})
            )
            config = fields(
                call,
                required,
                optional=("outputs", "trigger_rule", "retry", "attempt_invariant")
                + ((*_WORKSPACE_FIELDS, "workspace", "inputs") if agent_step else ()),
            )
            if agent_step and "inputs" not in config:
                if "workspace" not in config:
                    raise SourceRefusal(
                        "Declare named inputs.", call.lineno, "DSL003", hint=_INPUT_HINT
                    )
                config["inputs"] = ast.copy_location(
                    ast.parse('[Input("data", PARAMS)]', mode="eval").body, call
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
                trigger = choice(rule, TriggerRule)
                if trigger not in RULES:
                    raise SourceRefusal(
                        "Use TriggerRule.ALL_SUCCESS, "
                        "TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS or "
                        "TriggerRule.ONE_SUCCESS.",
                        rule.lineno,
                    )
                declaration["trigger_rule"] = trigger
            native = "session" if agent_step else "result"
            default_port = "summary" if agent_step else "output"
            outputs = config.get("outputs")
            change = (
                agent_step
                and isinstance(outputs, ast.List)
                and any(
                    isinstance(item, ast.Call) and is_name(item.func, "VcsRef")
                    for item in outputs.elts
                )
            )
            if change and outputs is not None:
                _change_outputs(outputs, allow_summary=True)
                port = default_port
            else:
                port = _port(outputs, default_port, native)
            schema = schema_argument(
                config["output_schema"], models, include_dialect=True
            )
            schemas[name] = schema
            output: JsonObject = {"type": "StructuredOutput"}
            if agent_step:
                selected, settings = local_harness(config["harness"])
                declaration["config"] = {
                    "harness": selected,
                    **_agent_options(config, selected, settings),
                    "prompt": literal(config["prompt"], call.lineno),
                    "output_schema": schema,
                }
            else:
                output["schema"] = schema
            declaration["outputs"] = {
                native: {"type": "AgentSession" if agent_step else "CommandResult"},
                port: output,
                **({"change": {"type": "VcsRef"}} if change else {}),
            }
        if binding is not None:
            ports = declaration.get("outputs")
            names[binding] = _Binding(
                name,
                port,
                default_port,
                isinstance(ports, dict) and ports.get("change") == {"type": "VcsRef"},
            )
        nodes[name] = declaration
        if declaration["kind"] != "subgraph":
            pending[name] = config

    predecessors: dict[str, _Predecessors] = {name: {} for name in nodes}
    for name, config in pending.items():
        declaration = nodes[name]
        inputs = config["inputs"]
        bindings, input_schemas = _bind_inputs(
            name,
            inputs,
            names,
            imports,
            schemas,
            predecessors[name],
            prefix,
            publication="destination" in config,
        )
        _bind_workspace(
            config, declaration, bindings, names, imports, nodes, predecessors[name]
        )
        declaration["inputs"] = bindings
        if declaration["kind"] == "command" and "op" in config:
            declaration["config"] = _transform_config(
                config["op"], input_schemas, schemas[name], name, prefix
            )
        if declaration["kind"] == "branch":
            declaration["config"] = _branch_config(
                config, names, inputs.lineno, body=definitions is None
            )
            _bind_branch_targets(name, inputs.lineno, nodes, predecessors)
    _check_cycles(predecessors, prefix)
    return nodes, names, schemas
