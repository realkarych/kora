import asyncio
import json
import signal
import threading
from collections.abc import Callable, Coroutine, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import typer
from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import invalid_version
from kora.cli.output import (
    MAX_DISPLAYED_FINDINGS,
    ApiHint,
    api_message,
    human_json,
    invalid_argument,
    namespace_option,
    safe_text,
)
from kora.cli.wait import (
    AcceptedRunError,
    state_option,
    wait_for_result,
    wait_seconds,
)
from kora.client import ApiError, ClientError, KoraClient
from kora.client.documents import (
    NAMESPACE,
    DocumentProblem,
    GraphDeployment,
    GraphDocumentError,
    graph_deployment,
    read_graph_deployment,
)
from kora.client.errors import Outcome
from kora.client.graph_diagnostics import graph_diagnostics
from kora.client.personal import STATE_VARIABLE, PersonalRuntime
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    NAMESPACE_VARIABLE,
    ClientConfigurationError,
    ConfigurationProblem,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import (
    IDEMPOTENCY_KEY,
    CandidateListing,
    DeployedGraphVersion,
    GraphDefault,
    GraphPreflight,
    GraphState,
    SavedRunResult,
    StagedCandidate,
    TriggeredRun,
)
from kora.ir.json import JsonObject
from kora.models.graphs import OpaqueObject
from kora.models.launchable_graphs import SetDefaultCommand
from kora.models.preflight import AccountStatus, ExecutorEvidence
from kora.models.runs import SkippedRun, TriggerRequest
from kora.observability import (
    CATALOG,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
)
from kora.observability.signals import own_signal_wakeup

EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_CONFIGURATION = 78
DOCUMENT_PREFIX = "kora: invalid graph document"
DEPLOY_BUSY = "Request failed during deploy. Retry with the same graph."
START_BUSY = (
    "Request failed during start. Retry with the same --idempotency-key and inputs "
    "if supplied. Without a key, check for an existing run before retrying."
)
Result = TypeVar("Result")
PREFLIGHT_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.preflight.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora preflight finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)
DEPLOY_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.deploy.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora deploy finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)

GRAPH_STATE_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.graph_state.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "personal graph state lookup finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)

CANDIDATES_FINISHED: EventSpec = CATALOG.register(
    EventSpec(
        "cli.candidates.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "a team candidate operation finished",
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


def _deployment(
    path: Path, diagnostics: ProcessDiagnostics, as_json: bool
) -> GraphDeployment:
    if path.suffix.lower() == ".py":
        from kora.cli.compile import validated_graph

        compiled = validated_graph(diagnostics, path, as_json=as_json)
        return graph_deployment(compiled.document)
    return read_graph_deployment(path)


def _summary(deployed: DeployedGraphVersion) -> str:
    response = deployed.response
    action = "reused" if response.reused else "published"
    return (
        f"{action} graph version {response.graph_version_id} "
        f"(number {response.number}, deployment {response.deployment_digest})"
    )


def _run_with_signal_wakeup(
    call: Callable[[], Coroutine[None, None, Result]],
) -> Result:
    with asyncio.Runner() as runner:
        use_wakeup = (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGINT) is signal.default_int_handler
        )
        with own_signal_wakeup(runner.get_loop()) if use_wakeup else nullcontext():
            return runner.run(call())


def report(
    diagnostics: ProcessDiagnostics,
    finished: EventSpec,
    call: Callable[[], Coroutine[None, None, Result]],
    as_json: bool,
    summary: Callable[[Result], str],
    document: Callable[[Result], JsonObject],
    *,
    unknown_hint: str | None = None,
    configuration_hint: str | None = None,
    api_hints: Mapping[str, ApiHint] | None = None,
    api_overrides: Mapping[str, str] | None = None,
) -> Result:
    logger = diagnostics.logger(CLI_COMPONENT)
    try:
        result = _run_with_signal_wakeup(call)
    except ClientConfigurationError as error:
        if error.problem is ConfigurationProblem.PERMISSIONS:
            message = "Check state ownership (0700 directories, 0600 files)."
        elif error.variable == STATE_VARIABLE:
            message = configuration_hint or (
                "unavailable or unsafe personal profile. "
                "Run 'kora up' first, or set KORA_URL and KORA_TOKEN."
            )
        else:
            message = (
                f"invalid client configuration: {error.variable}: {error.problem.value}"
            )
            if configuration_hint:
                message += f"\n{configuration_hint}"
        invalid_argument(
            message,
            as_json,
            exit_code=EXIT_CONFIGURATION,
            details={"field_path": error.variable, "rule": error.problem.value},
        )
    except GraphDocumentError as error:
        problem = error.problem.value
        details: dict[str, object] = {"problem": problem}
        position = ""
        if error.position is not None:
            line, column = error.position
            position = f" (line {line}, column {column})"
            details.update(line=line, column=column)
        if as_json:
            invalid_argument("invalid graph document", as_json, details=details)
        guidance = ""
        if error.missing:
            problem = "file not found"
        elif error.problem is DocumentProblem.NOT_JSON:
            problem = "input is empty or not valid JSON"
            guidance = ". Check kora compile output and stderr."
        elif error.problem is DocumentProblem.NOT_YAML:
            problem = "input is not valid YAML"
        _stderr(f"{DOCUMENT_PREFIX}: {problem}{position}{guidance}")
        raise typer.Exit(EXIT_USAGE) from None
    except AcceptedRunError as failure:
        error = failure.error
        api = isinstance(error, ApiError)
        logger.emit(
            finished, outcome="api_error" if api else "client_error", code=error.code
        )
        if as_json:
            typer.echo(json.dumps(failure.document()))
        else:
            if isinstance(error, ApiError):
                _stderr(api_message(error, None))
            else:
                _stderr(f"kora: {error.code}: {error}")
            _stderr(f"Run {failure.run.run_id} was accepted. {failure.run.recovery()}")
        raise typer.Exit(EXIT_FAILURE) from None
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
    return result


async def deploy_with_retry(
    client: KoraClient, deployment: GraphDeployment
) -> DeployedGraphVersion:
    with graph_diagnostics(deployment):
        for delay in (0.1, 0.25, 0.5):
            try:
                return await client.deploy(deployment.namespace, deployment.request)
            except ApiError as error:
                if error.status != 503 or error.code != "API011":
                    raise
            await asyncio.sleep(delay)
        return await client.deploy(deployment.namespace, deployment.request)


def _preflight(
    deployment: GraphDeployment, params: JsonObject, options: str, as_json: bool
) -> None:
    from kora.cli.parameters import run_parameter_issue

    issue = run_parameter_issue(deployment.request.ir, params)
    if issue is None:
        return
    message = "Request validation failed."
    if not as_json:
        expectation = (
            f" Expected {safe_text(issue.expected)}." if issue.expected else ""
        )
        message = (
            f"API003: {issue.field_path} ({issue.rule}).{expectation} "
            "No deployment was attempted. Check graph.params in the source. "
            "Inspect any existing default with "
            f"kora launchable-graphs {deployment.request.graph}{options}."
        )
    invalid_argument(
        message,
        as_json,
        exit_code=EXIT_FAILURE,
        details={
            "field_path": issue.field_path,
            "rule": issue.rule,
            "expected": issue.expected,
        },
    )


def _deployment_notice(graph: str, deployed: DeployedGraphVersion, options: str) -> str:
    response = deployed.response
    version = response.graph_version_id
    label = f"graph version {version} (number {response.number})"
    if response.reused:
        return f"Reused {label}. Deployment left the default unchanged."
    notice = (
        f"Published {label} and made it the default.\n"
        f"Check the current default with kora launchable-graphs {graph}{options}"
    )
    if response.number == 1:
        return notice + "\nThis is the first publication. There is no previous version."
    return (
        notice
        + "\nTo roll back, replace gv_PREVIOUS with the ID from the previous receipt.\n"
        f"  kora set-default {graph} --graph-version gv_PREVIOUS "
        f"--expected-graph-version {version}{options}"
    )


def _requests_codex_mcp(ir: JsonObject) -> bool:
    from kora.ir.agent_secrets import execution_nodes
    from kora.ir.document import GraphDocument
    from kora.ir.topology import AgentNode

    try:
        document = GraphDocument.model_validate(ir)
    except ValidationError:
        return False
    return any(
        isinstance(node, AgentNode)
        and node.config.harness == "codex"
        and node.config.mcp is True
        and node.config.media_mode != "native"
        for _, node, _ in execution_nodes(document)
    )


def _preflight_summary(checked: GraphPreflight, ir: JsonObject) -> str:
    from kora.ir.deployment_checks import SECRETS_HINT

    status = checked.response
    findings = status.installation
    accounts = {
        AccountStatus.NOT_REQUIRED: "not required",
        AccountStatus.REQUIRES_PUBLICATION: "check again after first publication",
        AccountStatus.ENABLED: "enabled",
        AccountStatus.UNAVAILABLE: "unavailable",
    }
    executors = {
        ExecutorEvidence.PERSONAL_UNVERIFIED: "personal worker not checked",
        ExecutorEvidence.UNBOUND: "no worker configured for this installation",
        ExecutorEvidence.INACTIVE: "worker inactive",
        ExecutorEvidence.MISMATCH: "worker does not match this profile or namespace",
        ExecutorEvidence.UNSUPPORTED_POLICY: "worker cannot enforce namespace policy",
        ExecutorEvidence.AUTHORITY_UNAVAILABLE: "worker authority unavailable",
        ExecutorEvidence.NOT_REGISTERED: "no current worker registration",
        ExecutorEvidence.RECORDED_ONLY: "recorded responses only",
        ExecutorEvidence.REGISTRATION_ONLY: "registered, live execution unverified",
    }
    lines = [
        f"Graph support  {'supported' if findings.valid else 'unsupported'}",
        f"Start permission  {'granted' if status.operator else 'missing'}",
        f"Graph account  {accounts[status.account]}",
        f"Executor  {executors[status.executor]}",
    ]
    if (
        status.executor is ExecutorEvidence.PERSONAL_UNVERIFIED
        and findings.valid
        and _requests_codex_mcp(ir)
    ):
        lines.append(
            "Codex MCP  Define each server in your Codex user config.toml. "
            "Kora disables a server if any of its settings come from a project "
            "or -c flags (sessionFlags). Check tool availability separately."
        )
    for label, issues, omitted in (
        ("Error", findings.errors, findings.errors_omitted),
        ("Warning", findings.warnings, findings.warnings_omitted),
    ):
        for issue in issues[:MAX_DISPLAYED_FINDINGS]:
            node = f" ({safe_text(issue.node)})" if issue.node else ""
            lines.append(f"{label} {issue.code}{node}  {safe_text(issue.message)}")
            if issue.path == ("secrets",) and issue.hint == SECRETS_HINT:
                lines.append(f"  secrets: {SECRETS_HINT}")
        if omitted or len(issues) > MAX_DISPLAYED_FINDINGS:
            lines.append("Additional findings omitted.")
    lines.append(
        "No version published or worker reserved. Access is checked again at start."
    )
    return "\n".join(lines)


def preflight_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    path: Path,
    as_json: bool,
) -> None:
    async def call() -> tuple[GraphPreflight, JsonObject]:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        deployment = _deployment(path, diagnostics, as_json)
        async with settings.client(diagnostics) as client:
            with graph_diagnostics(deployment):
                checked = await client.preflight(
                    deployment.namespace, deployment.request
                )
                return checked, deployment.request.ir

    checked, _ = report(
        diagnostics,
        PREFLIGHT_FINISHED,
        call,
        as_json,
        lambda result: _preflight_summary(*result),
        lambda result: result[0].document,
        api_hints={"API011": "Retry preflight with the same graph."},
    )
    if not checked.response.installation.valid:
        raise typer.Exit(EXIT_FAILURE)


def deploy_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    path: Path,
    as_json: bool,
) -> None:
    async def call() -> DeployedGraphVersion:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        deployment = _deployment(path, diagnostics, as_json)
        async with settings.client(diagnostics) as client:
            return await deploy_with_retry(client, deployment)

    report(
        diagnostics,
        DEPLOY_FINISHED,
        call,
        as_json,
        _summary,
        lambda deployed: deployed.document,
        api_hints={"API011": DEPLOY_BUSY},
    )


def stage_candidate_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    path: Path,
    expected_revision: int,
    as_json: bool,
) -> None:
    async def call() -> StagedCandidate:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        deployment = _deployment(path, diagnostics, as_json)
        async with settings.client(diagnostics) as client:
            with graph_diagnostics(deployment):
                return await client.stage_candidate(
                    deployment.namespace,
                    deployment.request,
                    expected_revision=expected_revision,
                )

    report(
        diagnostics,
        CANDIDATES_FINISHED,
        call,
        as_json,
        lambda saved: (
            f"Trial only  {saved.response.graph}  {saved.response.candidate_id}  "
            f"author {saved.response.author_id}"
        ),
        lambda saved: saved.document,
        unknown_hint="Check kora candidates or repeat the same submission.",
        api_overrides={
            "API002": "Check the graph account, revision and trial capacity."
        },
    )


def candidates_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    graph: str,
    as_json: bool,
) -> None:
    async def call() -> CandidateListing:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        selected = read_namespace(environment, namespace)
        if not NAMESPACE.fullmatch(graph):
            invalid_argument("invalid graph identifier", as_json)
        async with settings.client(diagnostics) as client:
            return await client.candidates(selected, graph)

    def summary(result: CandidateListing) -> str:
        status = result.response
        return "\n".join(
            (
                f"{status.graph}  {status.mode}  revision {status.revision}  "
                f"default {status.default_version}",
                f"Namespace ID {status.namespace_id}  Graph ID {status.graph_id}",
                *(
                    f"Trial {row.number}  {row.candidate_id}  author {row.author_id}"
                    for row in status.candidates
                ),
            )
        )

    report(
        diagnostics,
        CANDIDATES_FINISHED,
        call,
        as_json,
        summary,
        lambda result: result.document,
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
    hints: dict[str, ApiHint] = {}

    async def call() -> GraphDefault:
        try:
            command = SetDefaultCommand(
                namespace=read_namespace(environment, namespace),
                graph=graph,
                graph_version=graph_version,
                expected_graph_version=expected_graph_version,
            )
        except ValidationError:
            invalid_argument("invalid graph or version identifier", as_json)
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        hints["API002"] = (
            "Check the current default with "
            f"kora launchable-graphs {command.graph}{namespace_option(namespace)}"
            f"{state_option(settings.state_dir)} before retrying."
        )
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
        api_hints=hints,
    )


@dataclass(frozen=True, slots=True)
class TriggerOptions:
    graph: str | Path | Callable[[PersonalRuntime | None], GraphDeployment]
    namespace: str | None
    graph_version: str | None
    idempotency_key: str | None
    allow_unenforced_secrets: bool
    parameters: tuple[str, ...] = ()
    rotation_target_id: str | None = None
    wait: bool = False
    timeout: str | None = None


def _trigger_summary(triggered: TriggeredRun, follow_up: str) -> str:
    response = triggered.response
    if isinstance(response, SkippedRun):
        return "skipped: an earlier run of the graph is still outstanding"
    action = "replayed" if triggered.replayed else "accepted"
    existing = ", existing run" if triggered.replayed else ""
    run = response.run_id + follow_up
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
    *,
    saved_summary: Callable[[SavedRunResult, str], str] | None = None,
    configuration_hint: str | None = None,
    before_connect: Callable[[], None] | None = None,
) -> None:
    from kora.cli.parameters import (
        NumericParameterError,
        ParameterSyntaxError,
        trigger_parameters,
    )

    seconds = wait_seconds(options.wait, options.timeout, as_json)
    key = options.idempotency_key
    if key is not None and IDEMPOTENCY_KEY.fullmatch(key) is None:
        invalid_argument("invalid --idempotency-key", as_json)
    try:
        params = OpaqueObject(trigger_parameters(options.parameters))
        request = TriggerRequest(
            params=params,
            graph_version=options.graph_version,
            allow_unenforced_secrets=options.allow_unenforced_secrets,
            rotation_target_id=options.rotation_target_id,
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
        invalid_argument("invalid trigger arguments", as_json)

    if before_connect is not None:
        before_connect()
    hints: dict[str, ApiHint] = {}
    follow_up = ""
    retry = (
        "Retry with --idempotency-key using the same key and arguments."
        if key is not None
        else "Without an idempotency key, retrying can create another run."
    )

    async def call() -> TriggeredRun | SavedRunResult:
        nonlocal follow_up
        target = options.graph
        settings = read_client_settings(
            environment,
            CLI_CREDENTIAL_VARIABLE,
            personal_default=not isinstance(target, str),
        )
        deployment = None
        if not isinstance(target, str):
            deployment = (
                _deployment(target, diagnostics, as_json)
                if isinstance(target, Path)
                else target(settings.service)
            )
            namespace = deployment.namespace
            if options.namespace is not None or NAMESPACE_VARIABLE in environment:
                if read_namespace(environment, options.namespace) != namespace:
                    invalid_argument(
                        "namespace does not match the graph document", as_json
                    )
            graph = deployment.request.graph
        else:
            graph = target
            namespace = read_namespace(environment, options.namespace)
        follow_up = namespace_option(namespace) + state_option(settings.state_dir)
        if deployment is not None:
            _preflight(deployment, params, follow_up, as_json)

        start = request
        deployed = None
        async with settings.client(diagnostics) as client:
            if deployment is not None:
                hints["API011"] = (
                    DEPLOY_BUSY + " Reuse the same --idempotency-key if supplied."
                )
                deployed = await deploy_with_retry(client, deployment)
                start = TriggerRequest(
                    params=params,
                    graph_version=deployed.response.graph_version_id,
                    allow_unenforced_secrets=options.allow_unenforced_secrets,
                    rotation_target_id=options.rotation_target_id,
                )
            inspect = f"kora launchable-graphs {safe_text(graph)}{follow_up}"
            if start.graph_version is not None:
                inspect += f" --graph-version {safe_text(start.graph_version)}"
            hints["API003"] = (
                f"Check the parameter schema with {inspect}. "
                "Retry with the same --idempotency-key if supplied."
            )
            hints["API011"] = START_BUSY
            try:
                triggered = await client.trigger(namespace, graph, start, key)
            except (
                ApiError,
                ClientError,
                KeyboardInterrupt,
                asyncio.CancelledError,
            ) as error:
                if deployed is not None and not as_json:
                    _stderr(_deployment_notice(graph, deployed, follow_up))
                    if isinstance(error, (KeyboardInterrupt, asyncio.CancelledError)):
                        _stderr(
                            f"Start interrupted. Run acceptance is unknown. {retry}"
                        )
                raise
            receipt = triggered.response
            if seconds is None or isinstance(receipt, SkippedRun):
                return triggered
            try:
                return await wait_for_result(
                    client,
                    namespace,
                    receipt.run_id,
                    seconds,
                    as_json,
                    graph_version=receipt.graph_version_id,
                    state_dir=settings.state_dir,
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                if as_json:
                    typer.echo(receipt.model_dump_json())
                raise

    def summary(result: TriggeredRun | SavedRunResult) -> str:
        if isinstance(result, TriggeredRun):
            return _trigger_summary(result, follow_up)
        if saved_summary is not None:
            return saved_summary(result, follow_up)
        return human_json(result.response.output)

    report(
        diagnostics,
        TRIGGER_FINISHED,
        call,
        as_json,
        summary,
        lambda result: result.document,
        api_hints=hints,
        configuration_hint=configuration_hint,
        unknown_hint=f"Kora may already have accepted this start. {retry}",
    )


def graph_state_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    namespace: str | None,
    graph: str,
    as_json: bool,
    *,
    rotation: bool,
) -> None:
    async def call() -> GraphState:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        selected = read_namespace(environment, namespace)
        if not NAMESPACE.fullmatch(graph):
            invalid_argument("invalid graph identifier", as_json)
        async with settings.client(diagnostics) as client:
            if rotation:
                return await client.get_rotation(selected, graph)
            return await client.get_graph_state(selected, graph)

    report(
        diagnostics,
        GRAPH_STATE_FINISHED,
        call,
        as_json,
        lambda result: json.dumps(result.document, indent=2),
        lambda result: result.document,
    )
