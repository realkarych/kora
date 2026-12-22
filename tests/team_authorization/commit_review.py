import json
import os
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from httpx import AsyncClient

from kora.__main__ import serving_deployment_preparer
from kora.api.console_assets import ConsoleAssets
from kora.api.routes import ActiveCatalog
from kora.api.team_routes import TeamRoutes
from kora.db.connection import Database
from kora.engine.bound_approval import OpenedBoundApproval
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_server import (
    TEAM_REVIEW_REPOSITORIES_ENV,
    open_team_server,
    read_team_server_settings,
)
from tests.api.test_console_bound_inbox import BoundConsole
from tests.client.support import TlsMaterial, write_tls_material
from tests.engine.test_bound_approval import make_spec, open_case_approval
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.plugins.vcs.git_support import REPO
from tests.team_authorization.installed_browser import Console, IdentityProvider
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    sign_in_query,
)
from tests.team_authorization.test_team_server_cli_and_worker import (
    free_port,
    running_tls_server,
)


@dataclass(frozen=True, repr=False)
class ReviewInstallation:
    case: BoundConsole
    provider: IdentityProvider
    tls: TlsMaterial
    environment: dict[str, str]

    async def open_wait(
        self, repo: str = REPO, *, gate_digests: dict[str, str] | None = None
    ) -> OpenedBoundApproval:
        case = self.case
        spec = make_spec(
            case.run,
            case.world,
            repo=repo,
            gate_digests=gate_digests,
            wake_at=case.clock.now() + timedelta(minutes=5),
        )
        return await open_case_approval(case.database, case.run, spec)

    @asynccontextmanager
    async def serve(
        self, assets: ConsoleAssets, *, enabled: bool = True
    ) -> AsyncGenerator[Console]:
        case = self.case
        port = free_port()
        origin = f"https://127.0.0.1:{port}"
        env = self.environment | {"KORA_TEAM_HTTPS_ORIGIN": origin}
        if not enabled:
            del env[TEAM_REVIEW_REPOSITORIES_ENV]
        settings = read_team_server_settings(env, port=port, worker_port=0)
        transport = create_autospec(AsyncClient, instance=True)
        transport.send.side_effect = self.provider.exchange

        def sign_in(database: Database, _: AsyncClient) -> TeamRoutes:
            return team_routes(
                origin,
                assets,
                database,
                case.clock,
                replace(self.provider.client, redirect_uri=origin + CALLBACK),
                transport,
            )

        diagnostics = case.capture.diagnostics
        async with (
            open_team_server(
                settings,
                case.clock,
                diagnostics,
                serving_deployment_preparer(case.clock),
                team_factory=sign_in,
            ) as (apps, context),
            running_tls_server(apps.primary, context, port, diagnostics),
        ):
            assert apps.controller is apps.scheduler is None
            assert apps.worker is not None
            worker = apps.worker.application
            assert isinstance(worker, FastAPI)
            assert all(
                "/inbox" not in route.name.value
                for route in ActiveCatalog(worker).routes
            )
            yield Console(origin, self.tls, self.provider)

    @asynccontextmanager
    async def browser(self, *, enabled: bool = True) -> AsyncGenerator[AsyncClient]:
        context = ssl.create_default_context(cafile=str(self.tls.authority))
        async with (
            self.serve(self.case.team.console.assets, enabled=enabled) as console,
            AsyncClient(
                base_url=console.origin, verify=context, trust_env=False
            ) as browser,
        ):
            query = sign_in_query(await browser.get(LOGIN))
            self.provider.allow(query["nonce"], SUBJECT)
            response = await browser.get(
                CALLBACK, params={"code": CODE, "state": query["state"]}
            )
            assert response.status_code == 303
            yield browser


@pytest.fixture
def review_installation(
    bound_console: BoundConsole,
    storage_dir: Path,
    client: OidcClient,
    signer: RSAPrivateKey,
) -> ReviewInstallation:
    tls = write_tls_material(storage_dir)
    key = storage_dir / "oidc.pem"
    key.write_bytes(
        client.signing_key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return ReviewInstallation(
        bound_console,
        IdentityProvider(client, signer),
        tls,
        {
            "PATH": os.environ["PATH"],
            "KORA_DATABASE_URL": bound_console.database.settings.url.render_as_string(
                hide_password=False
            ),
            "KORA_TEAM_STORAGE_DIR": str(storage_dir / "store"),
            "KORA_TEAM_TLS_CERT_FILE": str(tls.certificate),
            "KORA_TEAM_TLS_KEY_FILE": str(tls.key),
            "KORA_TEAM_OIDC_ISSUER": client.issuer,
            "KORA_TEAM_OIDC_CLIENT_ID": client.client_id,
            "KORA_TEAM_OIDC_AUTH_ENDPOINT": client.authorization_endpoint,
            "KORA_TEAM_OIDC_TOKEN_ENDPOINT": client.token_endpoint,
            "KORA_TEAM_OIDC_PUBLIC_KEY_FILE": str(key),
            TEAM_REVIEW_REPOSITORIES_ENV: json.dumps(
                {REPO: str(bound_console.world.remote)}
            ),
        },
    )
