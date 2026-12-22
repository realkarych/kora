import asyncio
import json
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import typer
from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import invalid_version
from kora.cli.output import (
    ApiHint,
    api_message,
    invalid_argument,
    namespace_option,
    safe_text,
)
from kora.cli.parameters import (
    NumericParameterError,
    ParameterSyntaxError,
    trigger_parameters,
)
from kora.client import ApiError, ClientError
from kora.client.documents import (
    DocumentProblem,
    GraphDocumentError,
    read_graph_deployment,
)
from kora.client.errors import Outcome
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    ClientConfigurationError,
    ClientSettings,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import (
    IDEMPOTENCY_KEY,
    DeployedGraphVersion,
    GraphDefault,
    TriggeredRun,
)
from kora.ir.json import JsonObject
from kora.models.graphs import OpaqueObject
from kora.models.launchable_graphs import SetDefaultCommand
from kora.models.runs import SkippedRun, TriggerRequest
from kora.observability import (
    CATALOG,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
)

EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_CONFIGURATION = 78
CONFIGURATION_PREFIX = "kora: invalid client configuration"
DOCUMENT_PREFIX = "kora: invalid graph document"
Result = TypeVar("Result")
DEPLOY_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.deploy.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora deploy finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)

DEFAULT_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.set_default.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora set-default finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)

TRIGGER_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.trigger.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora trigger finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _stderr(text: str) -> None:
    typer.echo(text, err=True)


async def _deploy(
    settings: ClientSettings, path: Path, diagnostics: ProcessDiagnostics
) -> DeployedGraphVersion:
    deployment = read_graph_deployment(path)
    async with settings.client(diagnostics) as client:
        return await client.deploy(deployment.namespace, deployment.request)


def _summary(deployed: DeployedGraphVersion) -> str:
    response = deployed.response
    action = "reused" if response.reused else "published"
    return (
        f"{action} graph version {response.graph_version_id} "
        f"(number {response.number}, deployment {response.deployment_digest})"
    )


def report(
    diagnostics: ProcessDiagnostics,
    finished: EventSpec,
    call: Callable[[], Coroutine[None, None, Result]],
    as_json: bool,
    summary: Callable[[Result], str],
    document: Callable[[Result], JsonObject],
    *,
    unknown_hint: str | None = None,
    api_hints: Mapping[str, ApiHint] | None = None,
    api_overrides: Mapping[str, str] | None = None,
) -> None:
    logger = diagnostics.logger(CLI_COMPONENT)
    try:
        result = asyncio.run(call())
    except ClientConfigurationError as error:
        _stderr(f"{CONFIGURATION_PREFIX}: {error.variable}: {error.problem.value}")
        raise typer.Exit(EXIT_CONFIGURATION) from None
    except GraphDocumentError as error:
        problem = error.problem.value
        position = ""
        if error.position is not None:
            line, column = error.position
            position = f" (line {line}, column {column})"
        guidance = ""
        if not as_json:
            if error.missing:
                problem = "file not found"
            elif error.problem is DocumentProblem.NOT_JSON:
                problem = "input is empty or not valid JSON"
                guidance = ". Check kora compile output and stderr."
            elif error.problem is DocumentProblem.NOT_YAML:
                problem = "input is not valid YAML"
        _stderr(f"{DOCUMENT_PREFIX}: {problem}{position}{guidance}")
        raise typer.Exit(EXIT_USAGE) from None
    except ApiError as error:
        logger.emit(finished, outcome="api_error", code=error.code)
        if as_json:
            typer.echo(error.content.decode("utf-8"))
        elif api_overrides and error.code in api_overrides:
            _stderr(f"kora: {error.code}: {api_overrides[error.code]}")
        else:
            _stderr(api_message(error, api_hints))
        raise typer.Exit(EXIT_FAILURE) from None
    except ClientError as error:
        logger.emit(finished, outcome="client_error", code=error.code)
        if as_json:
            typer.echo(json.dumps(error.envelope()))
        else:
            _stderr(f"kora: {error.code}: {error}")
            if error.outcome is Outcome.UNKNOWN and unknown_hint is not None:
                _stderr(unknown_hint)
        raise typer.Exit(EXIT_FAILURE) from None
    logger.emit(finished, outcome="ok", code="none")
    typer.echo(json.dumps(document(result)) if as_json else summary(result))


def deploy_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    path: Path,
    as_json: bool,
) -> None:
    async def call() -> DeployedGraphVersion:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        return await _deploy(settings, path, diagnostics)

    report(
        diagnostics,
        DEPLOY_FINISHED,
        call,
        as_json,
        _summary,
        lambda deployed: deployed.document,
    )


def set_default_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    graph: str,
    graph_version: str,
    expected_graph_version: str,
    as_json: bool,
) -> None:
    async def call() -> GraphDefault:
        try:
            command = SetDefaultCommand(
                namespace=read_namespace(environment, namespace),
                graph=graph,
                graph_version=graph_version,
                expected_graph_version=expected_graph_version,
            )
        except ValidationError:
            _stderr("kora: invalid graph or version identifier")
            raise typer.Exit(EXIT_USAGE) from None
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.set_default(command)

    report(
        diagnostics,
        DEFAULT_FINISHED,
        call,
        as_json,
        lambda result: (
            f"{result.response.graph} defaults to {result.response.graph_version_id} "
            f"(number {result.response.number})"
        ),
        lambda result: result.document,
        api_hints={
            "API002": (
                "Check the current default with "
                f"kora launchable-graphs {safe_text(graph)} "
                "before retrying."
            )
        },
    )


@dataclass(frozen=True, slots=True)
class TriggerOptions:
    graph: str
    namespace: str | None
    graph_version: str | None
    idempotency_key: str | None
    allow_unenforced_secrets: bool
    parameters: tuple[str, ...] = ()


def _trigger_summary(triggered: TriggeredRun, namespace: str | None) -> str:
    response = triggered.response
    if isinstance(response, SkippedRun):
        return "skipped: an earlier run of the graph is still outstanding"
    action = "replayed" if triggered.replayed else "accepted"
    existing = ", existing run" if triggered.replayed else ""
    run = f"{response.run_id}{namespace_option(namespace)}"
    return (
        f"{action} run {response.run_id} "
        f"(graph version {response.graph_version_id}{existing})\n"
        "Check progress\n"
        f"  kora events {run}\n"
        "Read the result after the run succeeds\n"
        f"  kora result {run}"
    )


def trigger_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    options: TriggerOptions,
    as_json: bool,
) -> None:
    try:
        request = TriggerRequest(
            params=OpaqueObject(trigger_parameters(options.parameters)),
            graph_version=options.graph_version,
            allow_unenforced_secrets=options.allow_unenforced_secrets,
        )
    except (NumericParameterError, ParameterSyntaxError) as error:
        invalid_argument(error.message, as_json, details=error.details)
    except ValidationError as error:
        if any(
            issue["loc"] == ("graph_version",)
            for issue in error.errors(include_input=False, include_context=False)
        ):
            invalid_version(as_json)
        invalid_argument("invalid trigger arguments", as_json)
    except (ValueError, RecursionError):
        _stderr("kora: invalid trigger arguments")
        raise typer.Exit(EXIT_USAGE) from None
    key = options.idempotency_key
    if key is not None and IDEMPOTENCY_KEY.fullmatch(key) is None:
        _stderr("kora: invalid --idempotency-key")
        raise typer.Exit(EXIT_USAGE)

    async def call() -> TriggeredRun:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        namespace = read_namespace(environment, options.namespace)
        async with settings.client(diagnostics) as client:
            return await client.trigger(namespace, options.graph, request, key)

    def validation_hint() -> str:
        inspect = f"kora launchable-graphs {safe_text(options.graph)}"
        inspect += namespace_option(options.namespace)
        if options.graph_version is not None:
            inspect += f" --graph-version {safe_text(options.graph_version)}"
        return (
            f"Check all required inputs with {inspect}. "
            "Retry with the same --idempotency-key if supplied."
        )

    report(
        diagnostics,
        TRIGGER_FINISHED,
        call,
        as_json,
        lambda triggered: _trigger_summary(triggered, options.namespace),
        lambda triggered: triggered.document,
        api_hints={"API003": validation_hint},
        unknown_hint="Kora may already have accepted this start. "
        + (
            "If you retry, use the same key and arguments."
            if key is not None
            else "Without an idempotency key, retrying can create another run."
        ),
    )
