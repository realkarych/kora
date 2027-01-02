from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

import typer

from kora.observability import ProcessDiagnostics
from kora.standalone._commands.options import (
    StateDir,
    WaitTimeout,
    agent_profile,
    operator_profile,
    state_profile,
)


def register_setup(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(
        name="install-agent",
        short_help="Install a verified agent on Apple silicon.",
        help="Install a pinned version of Claude Code, Codex or Pi.",
    )
    def install_agent(
        agent: Annotated[str, typer.Argument(help="claude, codex or pi")],
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.install_agent import install_agent_command

        install_agent_command(environment, agent, as_json)

    @app.command(
        name="update",
        help="Check the latest release and get upgrade advice.",
    )
    def update(as_json: bool = typer.Option(False, "--json")) -> None:
        from kora.cli.install_agent import update_command

        update_command(environment, as_json)

    @app.command(
        short_help="Set up a personal service on macOS or Linux.",
        help="Start or reuse a private service. Search PATH for Codex, Claude Code "
        "or Pi in order. No downloads, sign-in or agent runs.",
    )
    def setup(
        port: Annotated[int, typer.Option("--port", min=0, max=65535)] = 0,
        state_dir: StateDir = None,
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Codex executable path (KORA_PERSONAL_CODEX)."
        ),
        pi: bool = typer.Option(False, "--pi", help="Use Pi (KORA_PERSONAL_PI)."),
        claude: bool = typer.Option(
            False, "--claude", help="Use Claude Code (KORA_PERSONAL_CLAUDE)."
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal import personal_command

        personal_command(
            agent_profile(environment, state_dir, claude, pi, path, as_json),
            as_json,
            port=port,
            codex=codex,
            pi=pi,
            claude=claude,
            setup=True,
        )

    @app.command(
        name="demo",
        short_help="Preview or run the bundled feedback graph.",
        help="Preview four sample messages offline. With --run, start or reuse the "
        "personal service, deploy feedback and wait for a real agent. New versions "
        "become the default. "
        "Repeating the command recovers the same run by default.",
    )
    def demo(
        run: bool = typer.Option(
            False, "--run", help="Send samples and use your personal subscription."
        ),
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Codex executable path with --run."
        ),
        pi: bool = typer.Option(False, "--pi", help="Select Pi with --run."),
        claude: bool = typer.Option(
            False, "--claude", help="Select Claude Code with --run."
        ),
        state_dir: StateDir = None,
        idempotency_key: str | None = typer.Option(
            None, "--idempotency-key", help="Optional. Use a new key for a fresh demo."
        ),
        timeout: WaitTimeout = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.demo import demo_command

        demo_command(
            agent_profile(environment, state_dir, claude, pi, path, as_json),
            diagnostics,
            run,
            idempotency_key,
            timeout,
            as_json,
            codex=codex,
            pi=pi,
            claude=claude,
        )

    @app.command(
        help="Start or reuse a private local personal service. Agents can run shell "
        "commands and access the web. Set KORA_REPOSITORIES to trusted Git paths or "
        "a JSON map of project names to path, rev and optional mcp before startup. "
        "For a folder with spaces, use a JSON key without spaces as the project name. "
        "Run kora down before changing projects or permissions."
    )
    def up(
        port: Annotated[int, typer.Option("--port", min=0, max=65535)] = 8000,
        state_dir: StateDir = None,
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Codex executable path."
        ),
        pi: bool = typer.Option(
            False,
            "--pi",
            help="Use Pi with a personal openai-codex login (KORA_PERSONAL_PI).",
        ),
        claude: bool = typer.Option(
            False,
            "--claude",
            help="Use Claude Code with a personal login (KORA_PERSONAL_CLAUDE).",
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal import personal_command

        personal_command(
            agent_profile(environment, state_dir, claude, pi, path, as_json),
            as_json,
            port=port,
            codex=codex,
            pi=pi,
            claude=claude,
        )

    @app.command(help="Stop the personal service and preserve its state.")
    def down(
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal import personal_command

        personal_command(state_profile(environment, state_dir), as_json)


def register_extensions(
    app: typer.Typer, environment: Mapping[str, str], diagnostics: ProcessDiagnostics
) -> None:
    @app.command(name="poll", help="Submit one trusted Personal poll item from stdin.")
    def poll(
        graph: str,
        version: str,
        sender: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal_extensions import poll_command

        poll_command(
            operator_profile(environment, state_dir),
            diagnostics,
            graph,
            version,
            sender,
            namespace,
            as_json,
        )

    @app.command(
        name="extensions",
        help="Install or remove a trusted Personal module.",
    )
    def extensions(
        action: str,
        version: str,
        node: str,
        module: Annotated[Path | None, typer.Argument()] = None,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.output import invalid_argument
        from kora.cli.personal_extensions import install_command

        if action not in ("install", "remove"):
            invalid_argument("Choose install or remove.", as_json)
        install_command(
            state_profile(environment, state_dir),
            version,
            node,
            module,
            None,
            action == "remove",
            as_json,
        )

    @app.command(
        name="secrets",
        help="Set a Personal secret from stdin or remove it.",
    )
    def secrets(
        action: str,
        version: str,
        node: str,
        alias: str,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.output import invalid_argument
        from kora.cli.personal_extensions import install_command

        if action not in ("set", "remove"):
            invalid_argument("Choose set or remove.", as_json)
        install_command(
            state_profile(environment, state_dir),
            version,
            node,
            None,
            alias,
            action == "remove",
            as_json,
        )
