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

STATIC = Path(__file__).parents[1] / "api" / "static"


@dataclass(frozen=True, slots=True)
class InstalledConsole:
    origin: str | None
    assets: ConsoleAssets

    @staticmethod
    def available() -> bool:
        return STATIC.exists()

    @classmethod
    def load(cls, origin: str | None) -> "InstalledConsole":
        try:
            assets = load_console_assets(STATIC)
        except ConsoleAssetError:
            raise ServingFailure(ServingRefusal.CONSOLE_CONFIGURATION) from None
        if origin is not None and origin.startswith("https://"):
            origin = origin.removesuffix(":443")
        return cls(origin, assets)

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
