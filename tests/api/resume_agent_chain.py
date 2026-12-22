import asyncio
import json
import sys
from pathlib import Path

from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.models.worker_claims import WorkerClaim
from kora.observability import LoggingSettings
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.personal_mcp import running_worker
from tests.api.test_report_scenario import recorded_service


async def resume(root: Path, run_id: str, answer: str) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(root)
    assert exists
    database = Database(settings, observe_sqlite_serving=True)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    work = root / "resumed"
    work.mkdir(mode=0o700)
    with captured("api", LoggingSettings(), "resume", clock.now) as capture:
        service = recorded_service(
            work, database, clock, capture, [answer], turns, delivered
        )
        try:
            await service.recover()
            async with asyncio.timeout(40), running_worker(service):
                second = await delivered.get()
        finally:
            await database.close_sqlite_serving()
    assert second.run_id == run_id
    assert delivered.empty()
    sys.stdout.write(json.dumps([second.model_dump(mode="json"), turns]))


if __name__ == "__main__":
    asyncio.run(resume(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
