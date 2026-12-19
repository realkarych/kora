import asyncio
import sys
from pathlib import Path

from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.models.worker_claims import WorkerClaim
from kora.observability import LoggingSettings
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.test_report_scenario import recorded_service

ANSWERS = {"cause": '{"ids":["A","B","D"]}', "symptom": '{"ids":["C","A","B"]}'}


def match_answer(prompt: str) -> tuple[str, None]:
    name = next(key for key in ANSWERS if f"same {key}." in prompt)
    return ANSWERS[name], None


async def resume(root: Path, run_id: str, first: str) -> None:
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
            work, database, clock, capture, match_answer, turns, delivered
        )
        try:
            await service.recover()
            async with asyncio.timeout(40), asyncio.TaskGroup() as group:
                group.create_task(service.run())
                try:
                    second = await delivered.get()
                    command = await delivered.get()
                finally:
                    service.stop()
        finally:
            await database.close_sqlite_serving()
    assert {first, second.node_path} == ANSWERS.keys()
    assert command.node_path == "compare"
    assert second.run_id == command.run_id == run_id
    assert len(turns) == 1
    assert delivered.empty()


if __name__ == "__main__":
    asyncio.run(resume(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
