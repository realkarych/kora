import json
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

import typer

from kora.cli.compile import validated_graph
from kora.cli.first_use import REMOTE_HINT, local_only, select_harness
from kora.cli.graphs import EXIT_CONFIGURATION, TriggerOptions, trigger_command
from kora.cli.output import human_json, invalid_argument
from kora.cli.personal import personal_command
from kora.cli.wait import state_option
from kora.client.documents import GraphDeployment, graph_deployment
from kora.client.personal import STATE_VARIABLE, PersonalRuntime
from kora.client.transport import SavedRunResult
from kora.observability import ProcessDiagnostics

SOURCE = Path(__file__).with_name("feedback.py.txt")
SAMPLES = {
    "M1": "My parcel is missing.",
    "M2": "I was charged twice.",
    "M3": "Where is my invoice?",
    "M4": "My shipment is late.",
}
DEFAULT_KEY = "kora-demo-feedback-v1"
EXPECTED = "Expect delivery for M1 and M4 and billing for M2 and M3."
NOTICE = (
    "A real run sends these four synthetic messages to the personal agent and "
    "uses your ChatGPT or Claude subscription. Publishing a new feedback version makes "
    "it the default."
)
RETRY = (
    "Repeat the same command to recover a run. Use a new --idempotency-key "
    "only for a new run."
)


def _preview(environment: Mapping[str, str], as_json: bool) -> None:
    selected = environment.get(STATE_VARIABLE)
    option = state_option(Path(selected).absolute()) if selected else ""
    command = f"kora demo --run{option}"
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "preview": True,
                    "graph": "feedback",
                    "params": SAMPLES,
                    "notice": NOTICE,
                    "command": command,
                    "idempotency_key": DEFAULT_KEY,
                    "retry": RETRY,
                }
            )
        )
        return
    inputs = "\n".join(f"  {key}  {message}" for key, message in SAMPLES.items())
    typer.echo(
        "Feedback preview. No deployment or agent run.\n"
        f"{inputs}\n{EXPECTED}\n\n{NOTICE}\n"
        f"Start or reuse the personal service with {command}\n"
        f"The default key is {DEFAULT_KEY}. {RETRY}"
    )


def _summary(saved: SavedRunResult, follow_up: str) -> str:
    result = saved.response
    run = result.run_id + follow_up
    return (
        f"Feedback run {result.run_id}\n{human_json(result.output)}\n{EXPECTED}\n"
        f"Read usage with kora result {run} --json\n"
        f"Open the run with kora open {run}\n{RETRY}"
    )


def demo_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run: bool,
    key: str | None,
    timeout: str | None,
    as_json: bool,
    *,
    codex: str | None,
    pi: bool,
    claude: bool,
) -> None:
    if not run:
        if codex is not None or pi or claude:
            invalid_argument("--codex, --pi and --claude require --run.", as_json)
        if key is not None or timeout is not None:
            invalid_argument("--idempotency-key and --timeout require --run.", as_json)
        _preview(environment, as_json)
        return
    if not local_only(environment):
        invalid_argument(REMOTE_HINT, as_json, exit_code=EXIT_CONFIGURATION)

    def deployment(service: PersonalRuntime | None) -> GraphDeployment:
        harness = select_harness(
            environment,
            codex,
            pi,
            claude,
            default=service.harness if service else "codex",
        )
        if service is None or harness is None or harness.name != service.harness:
            invalid_argument(
                "Select the running personal harness. Check kora doctor --personal.",
                as_json,
                exit_code=EXIT_CONFIGURATION,
            )
        try:
            source = SOURCE.read_text(encoding="utf-8")
            with TemporaryDirectory(prefix="kora-demo-") as directory:
                path = Path(directory) / "graph.py"
                path.write_text(
                    source.replace(
                        "Harness.CODEX", f"Harness.{service.harness.upper()}"
                    ),
                    encoding="utf-8",
                )
                compiled = validated_graph(diagnostics, path, as_json=as_json)
        except (OSError, UnicodeError):
            invalid_argument(
                "Cannot prepare the bundled feedback graph.",
                as_json,
                exit_code=EXIT_CONFIGURATION,
            )
        return graph_deployment(compiled.document)

    trigger_command(
        environment,
        diagnostics,
        TriggerOptions(
            deployment,
            None,
            None,
            DEFAULT_KEY if key is None else key,
            False,
            tuple(f"{name}={json.dumps(value)}" for name, value in SAMPLES.items()),
            wait=True,
            timeout=timeout,
        ),
        as_json,
        saved_summary=_summary,
        before_connect=lambda: personal_command(
            environment,
            as_json,
            port=0,
            codex=codex,
            pi=pi,
            claude=claude,
            setup=True,
            quiet=True,
        ),
        configuration_hint=(
            "unavailable or unsafe personal profile. Check your state directory "
            "or check kora doctor --personal."
        ),
    )
