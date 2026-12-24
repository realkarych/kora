from pathlib import Path
from typing import Literal

import pytest
import pytest_asyncio

from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from tests.cli.test_compile_command import compile_json


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def compiled_feedback_graph() -> bytes:
    compiled = await compile_json(Path("examples/feedback/graph.py").resolve())
    assert compiled.code == 0
    return compiled.stdout


@pytest.fixture
def accounts() -> GraphAccounts:
    return GraphAccounts()


@pytest.fixture
def directory() -> TeamDirectory:
    return TeamDirectory()


@pytest.fixture
def team_harness() -> Literal["codex", "pi"]:
    return "codex"
