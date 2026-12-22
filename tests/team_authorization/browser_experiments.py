import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest

from kora.api.console_assets import load_console_assets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import api_capture, connected, open_pilot
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_experiments import INPUT, designate, status_of
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_experiment_team_console(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    assert node
    assets = load_console_assets(Path("src/kora/api/static"))
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        _, report = await short_evaluation(pilot)
        reviewer = await designate(pilot, directory)
        owners = [case.colleague, report.plan.submitted_by, reviewer]
        async with connected(pilot, preparer, client, assets=assets) as (
            stand,
            authority,
        ):
            sessions: list[tuple[str, str]] = []
            for owner in owners:
                session = stand.team.console.sessions.start_team(owner)
                assert session
                sessions.append((session[0], session[1].csrf))
            document = json.dumps(
                {
                    "origin": str(stand.browser.base_url).rstrip("/"),
                    "sessions": sessions,
                    "source": INPUT,
                    "reviewer": reviewer,
                }
            )
            env = {
                name: os.environ[name]
                for name in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH")
                if name in os.environ
            }
            env.update(TMPDIR=str(tmp_path), NODE_EXTRA_CA_CERTS=str(authority))

            process = await asyncio.create_subprocess_exec(
                node,
                "web/tests/browser/team-experiments.ts",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            try:
                async with asyncio.timeout(80):
                    output, error = await process.communicate(document.encode())
            finally:
                if process.returncode is None:
                    process.terminate()
                    await process.wait()
            assert process.returncode == 0
            async with asyncio.timeout(20):
                await stand.worker.run_once()
            view = await status_of(stand)

            assert not output
            assert not error
            assert view.assigned == 1
            assert view.state == "paused"
