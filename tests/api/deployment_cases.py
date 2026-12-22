import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest_asyncio
from sqlalchemy import update

from kora.api.graph_deployment import PreparedDeployment, prepare_graph_deployment
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_deployment_writer import (
    GraphDeploymentTarget,
    PublishedGraphVersion,
    publish_graph_deployment,
)
from kora.api.graph_services import deployment_selection
from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import namespace
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.ir.agent_secrets import NamespaceSecretPolicy
from kora.ir.json import JsonObject
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.protocols.authentication import NamespaceGrant, Principal
from tests.cel_eval.isolated import isolated_owner
from tests.cel_eval.pattern_validation_scenarios import assert_settled
from tests.db.seed import FakeClock, Seeder
from tests.plugins.authentication.support import AuthorityClock, seed_case
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

HARNESS = "fake"
NAMESPACE = "example"
GRAPH = "skeleton"
OWNER = "person"
AT = datetime(2026, 11, 12, 9, 30, tzinfo=UTC)
BUILTIN_TYPES = ("AgentSession", "CommandResult", "StructuredOutput", "VcsRef")
SELECTORS = GraphDeploymentSelectors(
    authorized_namespace_name=NAMESPACE, route_graph=GRAPH, request_graph=GRAPH
)
LOCAL_CAPABILITIES = LocalRuntimeConfiguration(state_root=None).capabilities()
SELECTION = deployment_selection(HARNESS, LOCAL_CAPABILITIES)
DEFAULT_POLICY = NamespaceSecretPolicy(
    allow_unenforced_agent_secrets=False, require_network_enforcement=False
)
ALLOW_AGENT_SECRETS = NamespaceSecretPolicy(
    allow_unenforced_agent_secrets=True, require_network_enforcement=False
)


async def deployment_token(database: Database, namespace: str = NAMESPACE) -> str:
    case = await seed_case(database, namespace)
    authorization = case.request.authorization
    assert authorization is not None
    return authorization.removeprefix("Bearer ")


def write_graph(directory: Path, name: str, document: JsonObject) -> Path:
    path = directory / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def evaluation_clock() -> datetime:
    return AT


def skeleton_ir(
    *, harness: str = HARNESS, graph: str = GRAPH, namespace: str = NAMESPACE
) -> JsonObject:
    return deepcopy(
        {
            "ir_version": "1.0",
            "type_contracts": {
                name: {"builtin_revision": "1"} for name in BUILTIN_TYPES
            },
            "graph": {
                "id": graph,
                "namespace": namespace,
                "nodes": {
                    "agent": {
                        "kind": "agent",
                        "config": {
                            "harness": harness,
                            "prompt": "Summarize the repository.",
                            "workspace": {"repo": ""},
                        },
                        "outputs": {
                            "session": {"type": "AgentSession"},
                            "summary": {"type": "StructuredOutput"},
                        },
                    },
                    "gate": {
                        "kind": "command",
                        "depends_on": ["agent"],
                        "config": {"cmd": ["true"], "workspace": {"repo": ""}},
                        "outputs": {"result": {"type": "CommandResult"}},
                    },
                    "approve": {
                        "kind": "human_input",
                        "inputs": {
                            "gate": {
                                "type": "CommandResult",
                                "from": "gate",
                                "output": "result",
                            }
                        },
                        "config": {
                            "channel": "cli",
                            "timeout": "1h",
                            "on_expiry": "fail",
                        },
                        "outputs": {"response": {"type": "StructuredOutput"}},
                    },
                },
            },
            "runtime": {"runtime": "local", "vcs": "git"},
        }
    )


def with_agent_secret() -> JsonObject:
    ir = skeleton_ir()
    ir["secrets"] = {"aliases": {"API_TOKEN": "secret://env/API_TOKEN"}}
    nodes = cast(
        "dict[str, dict[str, dict[str, object]]]",
        cast("JsonObject", ir["graph"])["nodes"],
    )
    nodes["agent"]["config"]["secret_env"] = {"API_TOKEN": "API_TOKEN"}
    return ir


async def save_secret_policy(
    database: Database, namespace_id: str, policy: NamespaceSecretPolicy
) -> None:
    async with database.transaction() as writer:
        await writer.execute(
            update(namespace)
            .where(namespace.c.id == namespace_id)
            .values(policy=asdict(policy))
        )


def unresolved_predicate() -> JsonObject:
    ir = skeleton_ir()
    nodes = cast(
        "dict[str, dict[str, dict[str, object]]]",
        cast("JsonObject", ir["graph"])["nodes"],
    )
    gate = nodes["gate"]
    gate["inputs"] = {
        "summary": {
            "type": "StructuredOutput",
            "from": "agent",
            "output": "summary",
            "path": "x",
        }
    }
    gate["retry"] = {"max_attempts": 1, "predicate": "inputs.summary == 1"}
    return ir


def principal(namespace_id: str, token_id: str, owner: str = OWNER) -> Principal:
    return Principal(
        token_id=token_id,
        kind="user",
        owner=owner,
        namespaces=(NamespaceGrant(namespace_id=namespace_id, transcripts=True),),
        approve=True,
        platform=True,
        runtime=None,
    )


async def seeded_namespace(
    database: Database, name: str = NAMESPACE
) -> tuple[str, str]:
    async with database.transaction() as writer:
        seeder = Seeder(writer)
        namespace_id = await seeder.namespace(name)
        token_id = seeder.new_id()
    return namespace_id, token_id


@asynccontextmanager
async def owned_evaluator() -> AsyncGenerator[Evaluator]:
    with isolated_owner() as owner:
        opened = Evaluator(evaluation_clock, owner)
        try:
            yield opened
        finally:
            await opened.close()
            assert_settled(owner)


@pytest_asyncio.fixture
async def evaluator() -> AsyncGenerator[Evaluator]:
    async with owned_evaluator() as opened:
        yield opened


async def prepared(
    evaluator: Evaluator,
    ir: JsonObject | None = None,
    policy: NamespaceSecretPolicy = DEFAULT_POLICY,
) -> PreparedDeployment:
    result = await prepare_graph_deployment(
        skeleton_ir() if ir is None else ir,
        SELECTORS,
        SELECTION,
        policy,
        evaluator,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    )
    assert isinstance(result, PreparedDeployment)
    return result


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def default_prepared_deployment() -> PreparedDeployment:
    async with owned_evaluator() as opened:
        return await prepared(opened)


async def publish(
    database: Database,
    deployment: PreparedDeployment,
    namespace_id: str,
    token_id: str,
    owner: str = OWNER,
) -> PublishedGraphVersion:
    return await publish_graph_deployment(
        database,
        deployment,
        GraphDeploymentTarget(namespace_id, principal(namespace_id, token_id, owner)),
        identifiers=IdentifierGenerator(FakeClock(AT).now),
        at=AT,
    )


@pytest_asyncio.fixture
async def preparer() -> AsyncGenerator[DeploymentPreparer]:
    with isolated_owner() as owner:
        async with DeploymentPreparer(
            AuthorityClock(),
            owner,
            parameter_binding=parameter_binding(),
            binding=publication_binding(),
        ) as opened:
            yield opened
        assert_settled(owner)
