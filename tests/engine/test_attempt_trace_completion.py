import pytest
from sqlalchemy import select, update

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.tables import attempt, run
from kora.engine.agent_completion import finish_agent
from kora.ir import ErrorClass
from kora.ir.validation_diagnosis import ValidationDiagnosis
from tests.api.deployment_cases import evaluator
from tests.engine.test_agent_completion import REQUEST, claimed

__all__ = ["evaluator"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["ordinary", "experiment A", "experiment B"])
async def test_only_nonblind_failures_keep_diagnoses(
    database: Database, evaluator: Evaluator, key: str
) -> None:
    diagnosis = ValidationDiagnosis(
        stage="parse", rule="invalid_json", line=2, column=3
    )
    async with claimed(database, evaluator) as (authority, current):
        await authority.connection.execute(
            update(run).where(run.c.id == authority.run_id).values(idempotency_key=key)
        )

        await finish_agent(
            authority,
            current,
            request_digest=REQUEST,
            source_binding_digest=None,
            error=ErrorClass.ARTIFACT_INVALID,
            diagnosis=diagnosis,
        )
    async with database.read_transaction() as reader:
        saved = (
            await reader.execute(
                select(attempt.c.error_class, attempt.c.error).where(
                    attempt.c.id == current.attempt.id
                )
            )
        ).one()

    assert saved.error_class == "artifact_invalid"
    if key == "ordinary":
        assert saved.error == {"validation": diagnosis.model_dump(mode="json")}
    else:
        assert saved.error is None
