import asyncio
import json
import math
import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import cast

from anyio import AsyncFile, CapacityLimiter, to_thread
from anyio.lowlevel import checkpoint_if_cancelled
from mcp import MCPError, types
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from pydantic import Field, StrictStr, ValidationError

from kora.client import ApiError, ClientError, KoraClient
from kora.client.documents import GraphDocumentError, read_graph_deployment
from kora.client.errors import (
    COMPILE_ARGUMENT_CODE,
    INTERNAL_FAILURE_MESSAGE,
    LOCAL_VALIDATION_CODE,
    CompileArgument,
    compile_argument_findings,
    local_validation_error,
    validation_findings,
)
from kora.client.graph_diagnostics import graph_diagnostics
from kora.client.parameters import invalid_numeric_path, numeric_message
from kora.client.settings import ClientSettings
from kora.errors import CompileIncomplete
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.diagnostic_collection import DiagnosticCollectionError
from kora.ir.json import JsonObject, JsonValue
from kora.ir.parameter_issue import ParameterRule
from kora.ir.vcs_ref_json import (
    INVALID_SCALAR,
    NumericParameterError,
    parameter_float,
    unique_object,
)
from kora.mcp.operating import (
    EVAL_COMPARE_TOOL,
    EVALUATION_ACTION_TOOL,
    SCHEDULE_TOOL,
    TRIGGER_TOOL,
    OperatingTools,
)
from kora.mcp.results import MCP_COMPONENT, TOOL_FINISHED, tool_result, usage_error
from kora.models.candidates import Revision
from kora.models.errors import WireRecord
from kora.models.launchable_graphs import SetDefaultCommand
from kora.observability import ProcessDiagnostics


class StageArguments(WireRecord):
    path: StrictStr = Field(min_length=1)
    expected_revision: Revision


STAGE_TOOL = "kora_stage_candidate"
SET_DEFAULT_TOOL = "kora_set_default"
PREFLIGHT_TOOL = "kora_preflight"
DEPLOY_TOOL = "kora_deploy"
DEPLOY_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Path to a compiled JSON or YAML (.yaml, .yml) graph.",
        }
    },
    "required": ["path"],
    "additionalProperties": False,
}
DEPLOY_DESCRIPTION = (
    "Register a graph version from a local file path without external command "
    "files. Write the compiled IR document returned by kora_compile to a file first. "
    "Returns the API response with the version identity and digests. An "
    "equal document returns the existing version with reused true."
)
COMPILE_TOOL = "kora_compile"
COMPILE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Path of a local graph.py source."},
        "format": {"type": "string", "const": "json"},
    },
    "required": ["path", "format"],
    "additionalProperties": False,
}
COMPILE_DESCRIPTION = (
    "Compile a local Python graph to JSON IR. Returns the compiled IR document or "
    "validation findings. Write the document to a file and pass its local file path "
    "to kora_deploy. The tool parses the source without running it or "
    "contacting the API."
)
GraphCompiler = Callable[[Path], CompiledGraph | CompileFindings]
INVALID_INPUT_MESSAGE = "Use UTF-8 JSON with unique object keys."
_invalid_input = ContextVar("invalid_input", default=False)


class AuthoringTools:
    def __init__(
        self,
        client: KoraClient,
        diagnostics: ProcessDiagnostics,
        compile_source: GraphCompiler,
    ) -> None:
        self.client = client
        self.logger = diagnostics.logger(MCP_COMPONENT)
        self._compile_source: GraphCompiler = compile_source
        self._compile_limiter: CapacityLimiter = CapacityLimiter(1)
        self._compiling: bool = False

    def finished(self, tool: str, outcome: str, code: str) -> None:
        self.logger.emit(TOOL_FINISHED, tool=tool, outcome=outcome, code=code)

    async def list_tools(
        self,
        context: ServerRequestContext[object],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=DEPLOY_TOOL,
                    description=DEPLOY_DESCRIPTION,
                    input_schema=DEPLOY_SCHEMA,
                ),
                types.Tool(
                    name=COMPILE_TOOL,
                    description=COMPILE_DESCRIPTION,
                    input_schema=COMPILE_SCHEMA,
                ),
                types.Tool(
                    name=SET_DEFAULT_TOOL,
                    description="Select an active version for future unpinned "
                    "starts. Supply the current default as expected_graph_version.",
                    input_schema=SetDefaultCommand.model_json_schema(),
                ),
                types.Tool(
                    name=STAGE_TOOL,
                    description="Stage compiled JSON or YAML from a local path "
                    "as a trial only. Use the revision from kora_candidates.",
                    input_schema=StageArguments.model_json_schema(),
                ),
                types.Tool(
                    name=PREFLIGHT_TOOL,
                    description="Check a compiled JSON or YAML graph against this "
                    "installation without publishing or starting it. For Python "
                    "sources use kora_compile and save its JSON document first. "
                    "The report grants no access and reserves no worker.",
                    input_schema=DEPLOY_SCHEMA,
                ),
            ]
        )

    async def call_tool(
        self,
        context: ServerRequestContext[object],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        if _invalid_input.get():
            return usage_error(INVALID_INPUT_MESSAGE)
        arguments = params.arguments or {}
        if params.name == COMPILE_TOOL:
            return await self.compile(arguments)
        if params.name == SET_DEFAULT_TOOL:
            try:
                command = SetDefaultCommand.model_validate(arguments)
                selected = await self.client.set_default(command)
            except ValidationError:
                return usage_error("Invalid graph default arguments.")
            except ApiError as error:
                self.finished(SET_DEFAULT_TOOL, "api_error", error.code)
                return tool_result(error.body, is_error=True)
            except ClientError as error:
                self.finished(SET_DEFAULT_TOOL, "client_error", error.code)
                return tool_result(cast("JsonObject", error.envelope()), is_error=True)
            self.finished(SET_DEFAULT_TOOL, "ok", "none")
            return tool_result(selected.document)
        path: object = arguments.get("path")
        stage = None
        if params.name == STAGE_TOOL:
            try:
                stage = StageArguments.model_validate(arguments)
            except ValidationError:
                return usage_error("Invalid path or protection revision.")
        elif params.name not in (PREFLIGHT_TOOL, DEPLOY_TOOL):
            return usage_error("Unknown authoring tool.")
        elif set(arguments) != {"path"}:
            return usage_error(f"Call {params.name} with exactly one path argument.")
        if not isinstance(path, str) or not path:
            return usage_error("The path argument must be a nonempty string.")
        try:
            deployment = await asyncio.to_thread(read_graph_deployment, Path(path))
            with graph_diagnostics(deployment):
                if params.name == PREFLIGHT_TOOL:
                    result = await self.client.preflight(
                        deployment.namespace, deployment.request
                    )
                elif stage is not None:
                    result = await self.client.stage_candidate(
                        deployment.namespace,
                        deployment.request,
                        expected_revision=stage.expected_revision,
                    )
                else:
                    result = await self.client.deploy(
                        deployment.namespace, deployment.request
                    )
        except GraphDocumentError as error:
            self.finished(params.name, "document_error", error.problem.value)
            return usage_error(f"The graph document is invalid: {error.problem.value}.")
        except ApiError as error:
            self.finished(params.name, "api_error", error.code)
            return tool_result(error.body, is_error=True)
        except ClientError as error:
            self.finished(params.name, "client_error", error.code)
            return tool_result(cast("JsonObject", error.envelope()), is_error=True)
        self.finished(params.name, "ok", "none")
        return tool_result(result.document)

    async def compile(self, arguments: dict[str, object]) -> types.CallToolResult:
        path = arguments.get("path")
        if set(arguments) - {"path", "format"}:
            return self._compile_argument_error("arguments")
        if not isinstance(path, str) or not path:
            return self._compile_argument_error("path")
        if arguments.get("format") != "json":
            return self._compile_argument_error("format")
        if self._compiling:
            self.finished(COMPILE_TOOL, "busy", "busy")
            return usage_error("A graph compilation is already in progress.")
        self._compiling = True
        try:
            try:
                outcome, code, result = await to_thread.run_sync(
                    self._compile_result,
                    path,
                    abandon_on_cancel=False,
                    limiter=self._compile_limiter,
                )
            except Exception as error:
                await checkpoint_if_cancelled()
                self.finished(COMPILE_TOOL, "internal_error", "internal_error")
                raise MCPError(
                    types.INTERNAL_ERROR, INTERNAL_FAILURE_MESSAGE
                ) from error
            await checkpoint_if_cancelled()
            self.finished(COMPILE_TOOL, outcome, code)
            return result
        finally:
            self._compiling = False

    def _compile_argument_error(self, reason: CompileArgument) -> types.CallToolResult:
        self.finished(COMPILE_TOOL, "usage_error", COMPILE_ARGUMENT_CODE)
        return tool_result(compile_argument_findings(reason), is_error=True)

    def _compile_result(self, path: str) -> tuple[str, str, types.CallToolResult]:
        try:
            source = Path(path)
            result = self._compile_source(source)
        except DiagnosticCollectionError:
            return (
                "client_error",
                LOCAL_VALIDATION_CODE,
                tool_result(
                    local_validation_error("diagnostic_count_limit"), is_error=True
                ),
            )
        except CompileIncomplete:
            return (
                "internal_error",
                "internal_error",
                usage_error(INTERNAL_FAILURE_MESSAGE),
            )
        if isinstance(result, CompileFindings):
            return (
                "invalid",
                "findings",
                tool_result(
                    validation_findings(result.local_diagnostics(source)),
                    is_error=True,
                ),
            )
        return "ok", "none", tool_result(result.document)


def create_authoring_server(
    client: KoraClient,
    diagnostics: ProcessDiagnostics,
    *,
    compile_source: GraphCompiler = compile_graph,
) -> Server[object]:
    tools = AuthoringTools(client, diagnostics, compile_source)
    return Server(
        SERVER_NAMES["authoring"],
        on_list_tools=tools.list_tools,
        on_call_tool=tools.call_tool,
    )


SERVER_NAMES: dict[str, str] = {
    "authoring": "kora-authoring",
    "operating": "kora-operating",
}


INVALID_NUMBER_MESSAGE = numeric_message("params")
_numeric_error = ContextVar[str | None]("numeric_error", default=INVALID_NUMBER_MESSAGE)


class _ServerInput(AsyncFile[str]):
    async def readline(self) -> str:
        line = await super().readline()
        _invalid_input.set(True)
        if INVALID_SCALAR.search(line) is not None:
            return INVALID_SCALAR.sub("\ufffd", line)
        invalid: ParameterRule | None = None

        def check_number(token: str) -> float | None:
            nonlocal invalid
            if invalid is not None:
                return None
            try:
                return parameter_float(token)
            except NumericParameterError as error:
                invalid = error.rule
                return math.nan

        _numeric_error.set(INVALID_NUMBER_MESSAGE)
        try:
            request: JsonValue = json.loads(
                line,
                object_pairs_hook=unique_object,
                parse_float=check_number,
                parse_constant=check_number,
            )
            _invalid_input.set(False)
            if invalid is None:
                _numeric_error.set(None)
                return line
            if isinstance(request, dict) and request.get("method") == "tools/call":
                params = request.get("params")
                if isinstance(params, dict) and params.get("name") in (
                    TRIGGER_TOOL,
                    SCHEDULE_TOOL,
                ):
                    arguments = params.pop("arguments", None)
                    if isinstance(arguments, dict):
                        path = invalid_numeric_path(arguments.get("params"), "params")
                        _numeric_error.set(numeric_message(path or "params", invalid))
                    return json.dumps(request)
        except (ValueError, RecursionError):
            return line
        return line


@contextmanager
def _server_input() -> Generator[AsyncFile[str]]:
    with (
        os.fdopen(os.dup(0), "r", encoding="utf-8", errors="surrogateescape") as wire,
        open(os.devnull, "rb") as empty,
    ):
        os.dup2(empty.fileno(), 0)
        try:
            yield _ServerInput(wire)
        finally:
            os.dup2(wire.fileno(), 0)


async def serve_stdio(
    server_name: str, settings: ClientSettings, diagnostics: ProcessDiagnostics
) -> None:
    async with settings.client(diagnostics) as client:
        if server_name == "authoring":
            server = create_authoring_server(client, diagnostics)
        else:
            tools = OperatingTools(client, diagnostics)

            async def call_tool(
                context: ServerRequestContext[object],
                params: types.CallToolRequestParams,
            ) -> types.CallToolResult:
                if _invalid_input.get():
                    return usage_error(INVALID_INPUT_MESSAGE)
                message = _numeric_error.get()
                if message is not None and params.name in (
                    TRIGGER_TOOL,
                    SCHEDULE_TOOL,
                    EVAL_COMPARE_TOOL,
                    EVALUATION_ACTION_TOOL,
                ):
                    return usage_error(message)
                return await tools.call_tool(context, params)

            server = Server(
                SERVER_NAMES[server_name],
                on_list_tools=tools.list_tools,
                on_call_tool=call_tool,
            )
        with _server_input() as stdin:
            async with stdio_server(stdin=stdin) as (read_stream, write_stream):
                await server.run(
                    read_stream, write_stream, server.create_initialization_options()
                )
