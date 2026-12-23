import sys
from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.client.documents import NAMESPACE
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ExperimentResult
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.evaluations import COMMAND_BYTES
from kora.models.experiments import ExperimentCommand
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.experiment.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora experiment operation finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def experiment_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    graph: str,
    namespace: str | None,
    as_json: bool,
    *,
    labels: bool | None,
) -> None:
    check_namespace(namespace, as_json)
    if not NAMESPACE.fullmatch(graph):
        invalid_argument("Invalid graph name.", as_json)
    command = None
    if labels is None:
        try:
            command = ExperimentCommand.model_validate(
                decode_strict_json(
                    sys.stdin.buffer.read(COMMAND_BYTES + 1), COMMAND_BYTES, 12
                )
            )
        except (OSError, ValueError):
            invalid_argument(
                "Expected one experiment action as JSON (up to 32 KiB).", as_json
            )

    async def call() -> ExperimentResult:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            if command is not None:
                return await client.experiment_action(ns, graph, command)
            return await client.experiments(ns, graph, labels=bool(labels))

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda item: item.response.model_dump_json(indent=2),
        lambda item: item.document,
        configuration_hint=(
            "Experiments require a recorded team installation. "
            "Set KORA_URL and KORA_TOKEN using team credentials."
        ),
        unknown_hint="Retry the identical JSON with the same action key.",
    )
