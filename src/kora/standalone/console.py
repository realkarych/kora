from dataclasses import dataclass
from pathlib import Path

from kora.api.console_assets import (
    ConsoleAssetError,
    ConsoleAssets,
    load_console_assets,
)
from kora.api.console_routes import ConsoleRoutes
from kora.api.console_sessions import ConsoleSessions
from kora.api.serving import ServingFailure, ServingRefusal
from kora.db.connection import Database
from kora.plugins.authentication.static_token import (
    StaticTokenAuthenticator,
    credential_digest,
)
from kora.protocols.time import Clock


@dataclass(frozen=True, slots=True)
class InstalledConsole:
    origin: str
    assets: ConsoleAssets

    @classmethod
    def load(cls, origin: str) -> "InstalledConsole":
        try:
            assets = load_console_assets(Path(__file__).parents[1] / "api" / "static")
        except ConsoleAssetError:
            raise ServingFailure(ServingRefusal.CONSOLE_CONFIGURATION) from None
        return cls(origin.removesuffix(":443"), assets)

    def routes(
        self, database: Database, clock: Clock, authentication: StaticTokenAuthenticator
    ) -> ConsoleRoutes:
        return ConsoleRoutes(
            self.origin,
            self.assets,
            ConsoleSessions(clock),
            credential_digest,
            authentication.authenticate_digest,
            database,
        )
