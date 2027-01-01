from collections.abc import Mapping
from typing import Annotated

import typer

PATCH_HELP = (
    " For a Git step, find the successful attempt in kora events. "
    "For att_ID, look for kora-ID.patch beside the worktree on the worker. "
    "Personal uses KORA_WORKTREES_DIR or the worktrees folder in the state directory."
)
StateDir = Annotated[
    str | None,
    typer.Option(
        "--state-dir", help="Private personal service directory (KORA_STATE_DIR)."
    ),
]
Wait = Annotated[bool, typer.Option("--wait", help="Wait for the saved result.")]
WaitTimeout = Annotated[
    str | None,
    typer.Option(
        "--timeout", metavar="SECONDS", help="Wait 1 to 600 seconds (default 120)."
    ),
]
CURSOR_HELP = "Continue with the same --limit and filters used on the first page."
WEBHOOK_HTTPS_HELP = (
    "Local webhooks require the personal HTTPS console with a fixed, nonzero "
    "--port matching KORA_API_HTTPS_ORIGIN."
)


def state_profile(
    environment: Mapping[str, str], state_dir: str | None
) -> Mapping[str, str]:
    if state_dir is None:
        return environment
    return {**environment, "KORA_STATE_DIR": state_dir}


def agent_profile(
    environment: Mapping[str, str],
    state_dir: str | None,
    claude: bool,
    pi: bool,
    path: str | None,
    as_json: bool,
) -> Mapping[str, str]:
    from kora.cli.first_use import CLAUDE, PI
    from kora.cli.output import invalid_argument

    if path is None:
        return state_profile(environment, state_dir)
    if claude == pi:
        invalid_argument("An executable path requires --claude or --pi.", as_json)
    return {**state_profile(environment, state_dir), CLAUDE if claude else PI: path}


def operator_profile(
    environment: Mapping[str, str], state_dir: str | None
) -> Mapping[str, str]:
    from kora.cli.first_use import default_profile

    return default_profile(state_profile(environment, state_dir))
