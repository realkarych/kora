from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.database_cases import SELECTED_DATABASES
from tests.support.databases import DatabaseKind
from tests.team_authorization.evaluation_stand import api_capture
from tests.team_authorization.experiment_rehearsal import full_recorded_rehearsal
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


if DatabaseKind.POSTGRESQL in SELECTED_DATABASES:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("database_kind", [DatabaseKind.POSTGRESQL])
    async def test_full_recorded_rehearsal_blocks_imbalanced_release(
        case: TeamCase,
        directory: TeamDirectory,
        client: OidcClient,
        preparer: DeploymentPreparer,
        tmp_path: Path,
    ) -> None:
        await full_recorded_rehearsal(case, directory, client, preparer, tmp_path)
