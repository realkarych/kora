import asyncio
from functools import partial
from pathlib import Path

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
    personal_process,
)
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.coding import CodingWorkspace
from kora.plugins.harness.pi.coding_stream import read_coding_turn
from kora.plugins.harness.pi.personal import (
    profile_launch,
    run_gated_pi_turn,
    verified_pi_copy,
)
from kora.protocols.harness import SessionResult
from kora.protocols.lifetime import ProcessLaunch


def coding_launch(
    executable: Path, home: Path, root: Path, *, coding: CodingWorkspace
) -> ProcessLaunch:
    options = [
        "--approve",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--append-system-prompt",
        "Complete the requested work. Your final answer must be exactly one JSON "
        "object matching the provided output schema. No Markdown or code fences.",
    ]
    if coding.mcp:
        for extension in ("mcp", "codemode", "tool-search"):
            options.extend(("--extension", f"builtin:{extension}"))
    else:
        options.append("--no-mcp")
    for skill in coding.skills:
        options.extend(("--skill", str(skill)))
    options.append("--")
    options.extend(f"@{image}" for image in coding.images)
    launch = profile_launch(
        executable, home, root, options=tuple(options), search_path=coding.search_path
    )
    agent = root / "agent"
    (agent / "settings.json").write_bytes(
        canonical_bytes(
            {
                "images": {"autoResize": False},
                "retry": {"enabled": False},
                "compaction": {"enabled": False},
            }
        )
    )
    if coding.mcp and (home / "mcp.json").is_file():
        (agent / "mcp.json").symlink_to(home / "mcp.json")
    return launch


async def run_coding_turn(
    *,
    executable: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: PersonalUsageSink,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None = None,
    coding: CodingWorkspace,
) -> SessionResult:
    async with personal_process(
        executable=executable,
        profile=".pi/agent",
        copy=verified_pi_copy,
        build_launch=partial(coding_launch, coding=coding),
        deadline=deadline,
        stop=stop,
        closure=closure,
        worktree=coding.root,
    ) as (gate, _, _):
        try:
            return await run_gated_pi_turn(
                gate,
                prompt=prompt,
                output_schema=output_schema,
                sink=sink,
                deadline=deadline,
                stop=stop,
                closure=closure,
                read_turn=partial(
                    read_coding_turn, mcp=coding.mcp, images=len(coding.images)
                ),
            )
        except TimeoutError:
            raise_safe(PersonalTurnError("rpc_deadline"))
