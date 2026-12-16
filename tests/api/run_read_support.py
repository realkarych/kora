from hashlib import sha256
from pathlib import Path

from sqlalchemy import insert

from kora.db.connection import Database
from kora.db.tables import api_token
from tests.db.seed import Seeder

VIEWER_CREDENTIAL = "run-events-personal-credential"
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"


def authorization(token: str = VIEWER_CREDENTIAL) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


async def token(
    database: Database,
    namespace_id: str,
    credential: str = VIEWER_CREDENTIAL,
    kind: str = "user",
    *,
    transcripts: bool = False,
) -> str:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        identity = seed.new_id()
        await writer.execute(
            insert(api_token).values(
                id=identity,
                digest=sha256(credential.encode()).hexdigest(),
                kind=kind,
                owner="saved-actor",
                approve=False,
                platform=False,
                expires_at=None,
                runtime=None if kind == "user" else "local",
                namespaces=[{"namespace_id": namespace_id, "transcripts": transcripts}],
                **seed.stamps(),
            )
        )
        return identity
