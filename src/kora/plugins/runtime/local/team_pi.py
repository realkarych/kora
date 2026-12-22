import asyncio
import os
from contextlib import closing
from pathlib import Path
from typing import Literal

from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.team import TeamTurnRefused
from kora.plugins.harness.pi.team import team_turn
from kora.plugins.runtime.local.team_codex import (
    MODEL,
    Exchange,
    IsolatedTeam,
    OfflineEndpoint,
    TeamRequest,
    sandbox_launch,
)
from kora.protocols.harness import SessionResult
from kora.protocols.lifetime import ProcessLaunch
from kora.runner.filesystem import (
    open_directory_component,
    open_local_directory,
    open_private_file,
    read_private_file,
)
from kora.runner.identity import ArgumentMatch, NativeIdentityReader
from kora.runner.process_stdio import StdioReader
from kora.runner.processes import GatedProcess, ProcessCondition

PROVIDER = "kora-team"
PROVIDER_KEY = "KORA_PI_API_KEY"
_ARGUMENTS = (
    "--offline",
    "--mode",
    "json",
    "--print",
    "--model",
    f"{PROVIDER}/{MODEL}",
    "--no-session",
    "--no-approve",
    "--no-tools",
    "--no-mcp",
    "--no-extensions",
    "--no-skills",
    "--no-context-files",
    "--no-prompt-templates",
    "--no-themes",
    "--system-prompt",
    "Use only supplied text. Return one JSON object matching the provided schema. "
    "No Markdown. Use no tools.",
)


def _models(port: int) -> bytes:
    return canonical_bytes(
        {
            "providers": {
                PROVIDER: {
                    "api": "openai-responses",
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "apiKey": f"${PROVIDER_KEY}",
                    "models": [{"id": MODEL}],
                }
            }
        }
    )


def isolated_pi_launch(
    executable: Path, data: Path, port: int, credential: str, marker: str
) -> ProcessLaunch:
    agent = data / "agent"
    launch = sandbox_launch(
        executable,
        data,
        port,
        marker,
        harness="pi",
        arguments=_ARGUMENTS,
        variables={"PI_CODING_AGENT_DIR": str(agent), PROVIDER_KEY: credential},
    )
    agent.mkdir(mode=0o700)
    with closing(open_local_directory(agent)) as directory:
        descriptor = open_private_file(
            directory, "models.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL
        )
        with os.fdopen(descriptor, "wb") as file:
            file.write(_models(port))
    return launch


def agent_ready(agent: Path, port: int) -> bool:
    with closing(open_local_directory(agent)) as directory:
        files = set(os.listdir(directory.descriptor))
        stores = {"auth.json", "models-store.json"}
        expected = {"models.json", *stores}
        models = _models(port)
        if (
            files - expected - {name + ".lock" for name in stores}
            or read_private_file(directory, "models.json", len(models)) != models
        ):
            raise TeamTurnRefused()
        for lock in files - expected:
            try:
                descriptor = open_directory_component(directory.descriptor, lock)
            except FileNotFoundError:
                continue
            try:
                if os.listdir(descriptor):
                    raise TeamTurnRefused()
            finally:
                os.close(descriptor)
        if not expected <= files:
            return False
        for name in stores:
            value = read_private_file(directory, name, 2)
            if not value:
                return False
            if value != b"{}":
                raise TeamTurnRefused()
        return True


class IsolatedPi(IsolatedTeam):
    harness: Literal["pi"] = "pi"

    def prepare(
        self,
        data: Path,
        peer: OfflineEndpoint,
        credential: str,
        marker: str,
        request: TeamRequest,
    ) -> tuple[ProcessLaunch, Exchange]:
        launch = isolated_pi_launch(
            self.executable, data, peer.port, credential, marker
        )
        agent = data / "agent"

        async def exchange(gate: GatedProcess) -> SessionResult:
            reader, writer = gate.borrow_stdio()
            registration = gate.registration
            if registration is None or not isinstance(reader, StdioReader):
                raise TeamTurnRefused()
            process = registration.process
            identities = NativeIdentityReader()
            argv = (str(self.executable), *_ARGUMENTS)

            def confirm() -> bool:
                observed = gate.observe()
                return (
                    observed.condition is ProcessCondition.LIVE
                    and observed.live_members == (process,)
                    and identities.carries(process.pid, argv) is ArgumentMatch.EQUAL
                    and agent_ready(agent, peer.port)
                    and not reader.received
                    and not reader.input_closed
                    and request.confirm()
                )

            async with asyncio.timeout_at(request.deadline):
                while not agent_ready(agent, peer.port):
                    if (
                        request.stop.is_set()
                        or reader.received
                        or reader.input_closed
                        or peer.authenticated.is_set()
                    ):
                        raise TeamTurnRefused()
                    await asyncio.sleep(0.01)
            return await team_turn(
                reader,
                writer,
                prompt=request.prompt,
                schema=request.schema,
                deadline=request.deadline,
                stop=request.stop,
                confirm=confirm,
                authorize=request.authorize,
            )

        return launch, exchange
