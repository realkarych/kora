import asyncio
import json
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from textwrap import dedent
from typing import Literal

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import MAX_CAPTURE_BYTES, Capture, captured
from kora.db.connection import Database
from kora.db.tables import artifact_version, node_instance, run
from kora.db.transactions import (
    WriterTransaction,
    WriterTransactionError,
    writer_transaction,
)
from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.engine.agent_records import AgentArtifact
from kora.engine.report_inputs import BranchValue, SummarySource
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.personal_dag import builtin_config
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import (
    NamedInputs,
    PersonalDraft,
)
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import Level, LoggingSettings
from kora.plugins.harness.pi.personal_stream import MODEL as PI_MODEL
from kora.protocols.common import ProtocolContext
from kora.protocols.time import SystemClock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from kora.standalone.personal_service import PersonalService
from kora.standalone.report_result import ReportRequest
from tests.api.deployment_cases import DEFAULT_POLICY, preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import lifespan, storage_dir
from tests.api.test_compare_matches import no_result
from tests.api.test_report_scenario import recorded_service
from tests.engine.graph_output_cases import child

__all__ = ["preparer", "storage_dir"]

HEADER = """from kora import graph, node, branch, select, optional
from kora.artifacts import StructuredOutput
from pydantic import BaseModel

class Ids(BaseModel):
    ids: list[str]

class Conflict(BaseModel):
    id: str
    source: str

class Comparison(BaseModel):
    both: list[str]
    left_only: list[str]
    right_only: list[str]
    conflicts: list[Conflict]

class Change(BaseModel):
    field: str

class Message(BaseModel):
    id: str
    customer_id: str
    language: str

class Batch(BaseModel):
    items: list[Message]

class Score(BaseModel):
    score: int

class Winner(BaseModel):
    winner: str
    score: int

class Note(BaseModel):
    text: str

@graph(namespace="default", runtime="local")
def workflow():
"""


@dataclass
class Scenario:
    path: Path
    client: KoraClient
    database: Database
    delivered: asyncio.Queue[WorkerClaim]
    answers: dict[str, JsonObject]
    prompts: dict[str, JsonObject]
    states: dict[str, str]
    credential: str = field(repr=False)
    harness: Literal["codex", "pi"]
    run_id: str = ""
    version: str = ""
    number: int = 0

    async def execute(
        self,
        body: str,
        params: JsonObject,
        answers: dict[str, JsonObject],
        *,
        fails: bool = False,
    ) -> JsonObject:
        self.path.write_text(
            HEADER
            + "".join(
                "    " + line + "\n" for line in dedent(body).strip().splitlines()
            )
        )
        compiled = compile_graph(self.path)
        assert isinstance(compiled, CompiledGraph), compiled
        team = check_deployment_document(
            GraphDocument.model_validate(compiled.document),
            DeploymentSelection(self.harness, UNENFORCED, team_agent=True),
            DEFAULT_POLICY,
        )
        assert not team.deployable
        self.answers.clear()
        self.answers.update(answers)
        self.prompts.clear()
        self.number += 1
        deploy = DeployRequest(
            graph="workflow", ir=OpaqueObject(compiled.document), resources=()
        )
        release = (await self.client.deploy("default", deploy)).response
        self.version = release.graph_version_id
        request = TriggerRequest(
            params=OpaqueObject(params), graph_version=release.graph_version_id
        )

        accepted = (
            await self.client.trigger(
                "default", "workflow", request, f"dag-{self.number}"
            )
        ).response
        assert isinstance(accepted, AcceptedRun)
        self.run_id = accepted.run_id
        claims: list[str] = []
        async with asyncio.timeout(180):
            while True:
                claim = await self.delivered.get()
                claims.append(claim.node_path)
                async with self.database.read_transaction() as reader:
                    status = await reader.scalar(
                        select(run.c.status).where(run.c.id == claim.run_id)
                    )
                    rows = (
                        await reader.execute(
                            select(
                                node_instance.c.node_path,
                                node_instance.c.status,
                                node_instance.c.attempt_count,
                            ).where(node_instance.c.run_id == claim.run_id)
                        )
                    ).all()
                if status != "running":
                    break
        self.states = {row.node_path: row.status for row in rows}

        assert len(set(claims)) == len(claims)
        assert all(row.attempt_count == 0 for row in rows if row.status == "skipped")
        if fails:
            assert status == "failed", self.states
            await no_result(self.client, self.run_id)
            return {}
        assert status == "succeeded", self.states
        result = (await self.client.get_run_result("default", self.run_id)).response
        assert (
            result
            == (await self.client.get_run_result("default", self.run_id)).response
        )
        assert result.graph_version_id == release.graph_version_id
        assert len(result.usage) == len(self.prompts)
        cost = (await self.client.get_run_cost("default", self.run_id)).response
        assert cost.token_totals.input_tokens == 50 * len(self.prompts)
        return dict(result.output)


@pytest.fixture
def api_capture() -> Generator[Capture, None, None]:
    with captured(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "dag-test",
        SystemClock().now,
        max_bytes=8 * MAX_CAPTURE_BYTES,
    ) as capture:
        yield capture


@pytest_asyncio.fixture
async def scenario(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> AsyncGenerator[Scenario, None]:
    async with running_scenario(storage_dir, api_capture, preparer) as active:
        yield active


@asynccontextmanager
async def running_scenario(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    *,
    records: type[AgentRecords] = AgentRecords,
    storage: type[AgentArtifacts] = AgentArtifacts,
    slots: int = 1,
    harness: Literal["codex", "pi"] = "codex",
) -> AsyncGenerator[Scenario, None]:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    answers: dict[str, JsonObject] = {}
    prompts: dict[str, JsonObject] = {}

    def reply(prompt: str) -> tuple[str, None]:
        name = prompt.splitlines()[0]
        prompts[name] = json.loads(prompt.split("Input data (JSON)\n")[1])
        return json.dumps(answers[name]), None

    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        reply,
        [],
        delivered,
        slots=slots,
        harness=harness,
    )
    service.records = records(
        database, storage(service.root / "artifacts"), clock, service.identifiers
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            async with running_worker(service):
                yield Scenario(
                    storage_dir / "graph.py",
                    client,
                    database,
                    delivered,
                    answers,
                    prompts,
                    {},
                    issued.cli_credential,
                    harness,
                )
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_g36_chain_binds_every_revision(scenario: Scenario) -> None:
    body = """
    facts = node.agent(
        "facts",
        harness="codex",
        prompt="facts",
        inputs={"notes": "$params"},
        output_schema=Note,
    )
    draft = node.agent(
        "draft",
        harness="codex",
        prompt="draft",
        inputs={"notes": "$params", "facts": facts.summary},
        output_schema=Note,
    )
    review = node.agent(
        "review",
        harness="codex",
        prompt="review",
        inputs={"notes": "$params", "draft": draft.summary},
        output_schema=Note,
    )
    revision = node.agent(
        "revision",
        harness="codex",
        prompt="revision",
        inputs={"notes": "$params", "review": review.summary},
        output_schema=Note,
    )
    verify = node.agent(
        "verify",
        harness="codex",
        prompt="verify",
        inputs={"notes": "$params", "revision": revision.summary},
        output_schema=Note,
    )
    """
    facts: JsonObject = {"text": "CSV for 7 days"}
    answers: dict[str, JsonObject] = {
        "facts": facts,
        "draft": {"text": "CSV and ZIP for 7 days"},
        "review": {"text": "ZIP unsupported"},
        "revision": facts,
        "verify": facts,
    }

    result = await scenario.execute(body, facts, answers)
    versions = (
        await scenario.client.list_run_artifacts("default", scenario.run_id)
    ).response.items
    summaries = {
        item.node_path: item.id for item in versions if item.output_name == "summary"
    }
    lineage = {
        name: (
            await scenario.client.get_artifact_lineage(
                "default", summaries[name], direction="upstream"
            )
        ).response.items
        for name in tuple(answers)[1:]
    }

    assert result == facts
    assert len(versions) == 10
    previous = None
    for name in answers:
        assert scenario.prompts[name]["notes"] == facts
        if previous:
            assert scenario.prompts[name][previous] == answers[previous]
            edges = lineage[name]
            assert [
                (edge.input_name, edge.consumed_artifact_version_id) for edge in edges
            ] == [(previous, summaries[previous])]
        previous = name


@pytest.mark.asyncio
async def test_g39_three_way_intersection_and_audit(scenario: Scenario) -> None:
    body = """
    order = node.agent(
        "order",
        harness="codex",
        prompt="order",
        inputs={"rows": "$params"},
        output_schema=Ids,
    )
    amount = node.agent(
        "amount",
        harness="codex",
        prompt="amount",
        inputs={"rows": "$params"},
        output_schema=Ids,
    )
    card = node.agent(
        "card",
        harness="codex",
        prompt="card",
        inputs={"rows": "$params"},
        output_schema=Ids,
    )
    merge = node.transform(
        "merge",
        op="merge",
        inputs={
            "order": select(order.summary, "ids"),
            "amount": select(amount.summary, "ids"),
            "card": select(card.summary, "ids"),
        },
        spec={"mode": "intersect", "field": "ids"},
        output={"merged": StructuredOutput},
        output_schema=Ids,
    )
    audit = node.agent(
        "audit",
        harness="codex",
        prompt="audit",
        inputs={"checked": merge.merged},
        output_schema=Ids,
    )
    report = node.command(
        "report",
        op="project",
        inputs={"audit": audit.summary},
        spec={"ids": "audit.ids"},
        output_schema=Ids,
    )
    """
    answers: dict[str, JsonObject] = {
        "order": {"ids": ["A", "B"]},
        "amount": {"ids": ["B", "C"]},
        "card": {"ids": ["B", "D"]},
        "audit": {"ids": ["B"]},
    }

    result = await scenario.execute(body, {}, answers)
    checked = scenario.prompts["audit"]
    empty = await scenario.execute(
        body, {}, {**answers, "card": {"ids": []}, "audit": {"ids": []}}
    )
    empty_checked = scenario.prompts["audit"]
    await scenario.execute(body, {}, {**answers, "card": {}}, fails=True)

    assert result == {"ids": ["B"]}
    assert checked == {"checked": result}
    assert empty == {"ids": []}
    assert empty_checked == {"checked": empty}
    assert scenario.states["merge"] == scenario.states["report"] == "upstream_failed"


@pytest.mark.asyncio
async def test_g35_audit_only_the_active_branch(scenario: Scenario) -> None:
    body = """
    search = node.agent(
        "search",
        harness="codex",
        prompt="search",
        inputs={"data": "$params"},
        output_schema=Ids,
    )
    link = node.agent(
        "link",
        harness="codex",
        prompt="link",
        inputs={"match": search.summary},
        output_schema=Note,
    )
    review = node.agent(
        "review",
        harness="codex",
        prompt="review",
        inputs={"match": search.summary},
        output_schema=Note,
    )
    branch(
        "route",
        inputs={"choice": search.summary},
        when="size(inputs.choice.ids) == 1",
        then=link,
        otherwise=review,
    )
    audit = node.transform(
        "audit",
        op="project",
        inputs={"a": optional(link.summary), "b": optional(review.summary)},
        spec={"text": {"coalesce": ["a.text", "b.text"]}},
        trigger_rule="none_failed_min_one_success",
        output_schema=Note,
    )
    """
    single: dict[str, JsonObject] = {
        "search": {"ids": ["A"]},
        "link": {"text": "linked"},
    }
    many: dict[str, JsonObject] = {
        "search": {"ids": ["A", "B"]},
        "review": {"text": "review"},
    }

    linked = await scenario.execute(body, {}, single)
    linked_states = scenario.states
    reviewed = await scenario.execute(body, {}, many)
    review_states = scenario.states
    await scenario.execute(body, {}, {**single, "link": {}}, fails=True)

    assert linked == single["link"]
    assert linked_states["review"] == "skipped"
    assert reviewed == many["review"]
    assert review_states["link"] == "skipped"
    assert scenario.states["link"] == "failed"
    assert scenario.states["audit"] == "upstream_failed"


@pytest.mark.asyncio
async def test_g37_comparison_routes_and_attributes_conflicts(
    scenario: Scenario,
) -> None:
    body = """
    lexical = node.agent(
        "lexical",
        harness="codex",
        prompt="lexical",
        inputs={"issue": "$params"},
        output_schema=Ids,
    )
    semantic = node.agent(
        "semantic",
        harness="codex",
        prompt="semantic",
        inputs={"issue": "$params"},
        output_schema=Ids,
    )
    delta = node.transform(
        "delta",
        op="compare",
        inputs={
            "left": select(lexical.summary, "ids"),
            "right": select(semantic.summary, "ids"),
        },
        spec={"mode": "sets"},
        output={"comparison": StructuredOutput},
        output_schema=Comparison,
    )
    branch(
        "route",
        inputs={"delta": delta.comparison},
        when="size(inputs.delta.conflicts) == 0",
        then=recommend,
        otherwise=review,
    )
    recommend = node.transform(
        "recommend",
        op="project",
        inputs={"c": delta.comparison},
        spec={"ids": "c.both"},
        output_schema=Ids,
    )
    review = node.transform(
        "review",
        op="project",
        inputs={"c": delta.comparison},
        spec={"both": "c.both", "conflicts": "c.conflicts"},
        output_schema={"type": "object"},
    )
    """
    params: JsonObject = {"issue": "checkout/E17"}
    mixed: dict[str, JsonObject] = {
        "lexical": {"ids": ["B", "A"]},
        "semantic": {"ids": ["C", "B"]},
    }
    clean: JsonObject = {"ids": ["B"]}

    result = await scenario.execute(body, params, mixed)
    conflict_states = scenario.states
    reordered = await scenario.execute(
        body, params, {"lexical": {"ids": ["A", "B"]}, "semantic": {"ids": ["B", "C"]}}
    )
    recommendation = await scenario.execute(
        body, params, {"lexical": clean, "semantic": clean}
    )

    assert (
        result
        == reordered
        == {
            "both": ["B"],
            "conflicts": [
                {"id": "A", "source": "left"},
                {"id": "C", "source": "right"},
            ],
        }
    )
    assert conflict_states["recommend"] == "skipped"
    assert recommendation == clean
    assert scenario.states["review"] == "skipped"


@pytest.mark.asyncio
async def test_g38_nested_and_ordered_multiway(scenario: Scenario) -> None:
    nodes = """
    search = node.agent(
        "search",
        harness="codex",
        prompt="search",
        inputs={"query": "$params"},
        output_schema=Ids,
    )
    zero = node.transform(
        "zero",
        op="project",
        inputs={"result": search.summary},
        spec={"text": {"literal": "zero"}},
        output_schema=Note,
    )
    one = node.transform(
        "one",
        op="project",
        inputs={"result": search.summary},
        spec={"text": {"literal": "one"}},
        output_schema=Note,
    )
    many = node.transform(
        "many",
        op="project",
        inputs={"result": search.summary},
        spec={"text": {"literal": "many"}},
        output_schema=Note,
    )
    """
    nested = """
    branch(
        "empty",
        inputs={"ids": select(search.summary, "ids")},
        when="size(inputs.ids) == 0",
        then=zero,
        otherwise=nonempty,
    )
    nonempty = branch(
        "nonempty",
        inputs={"match": search.summary},
        when="size(inputs.match.ids) == 1",
        then=one,
        otherwise=many,
    )
    """
    cases = """
    branch(
        "route",
        inputs={"result": search.summary},
        cases=[
            ("size(inputs.result.ids) == 0", [zero]),
            ("size(inputs.result.ids) <= 1", (one,)),
        ],
        default=many,
    )
    """

    for routing, ids, expected in (
        (nested, [], "zero"),
        (nested, ["A"], "one"),
        (nested, ["A", "B"], "many"),
        (cases, [], "zero"),
        (cases, ["A", "B"], "many"),
    ):
        result = await scenario.execute(
            nodes + routing, {}, {"search": {"ids": [*ids]}}
        )

        assert result == {"text": expected}
        assert {
            key
            for key in ("zero", "one", "many")
            if scenario.states[key] == "succeeded"
        } == {expected}
        if routing == nested:
            assert scenario.states["nonempty"] == (
                "skipped" if not ids else "succeeded"
            )


@pytest.mark.asyncio
async def test_g41_mixed_projection_to_migration(scenario: Scenario) -> None:
    body = """
    old = node.agent(
        "old",
        harness="codex",
        prompt="old",
        inputs={"ddl": select("$params", "schema.old")},
        output_schema=Note,
    )
    new = node.agent(
        "new",
        harness="codex",
        prompt="new",
        inputs={"ddl": select("$params", "schema.new")},
        output_schema=Note,
    )
    previous = node.transform(
        "previous",
        op="project",
        inputs={"value": old.summary},
        spec={"text": "value.text"},
        output_schema=Note,
    )
    current = node.transform(
        "current",
        op="project",
        inputs={"value": new.summary},
        spec={"text": "value.text"},
        output_schema=Note,
    )
    delta = node.agent(
        "delta",
        harness="codex",
        prompt="delta",
        inputs={"before": previous.output, "after": current.output},
        output_schema=Change,
        output={"summary": StructuredOutput},
    )
    compat = node.agent(
        "compat",
        harness="codex",
        prompt="compat",
        inputs={
            "column": select(delta.summary, "field"),
            "type": select(current.output, "text"),
        },
        output_schema=Note,
    )
    migration = node.agent(
        "migration",
        harness="codex",
        prompt="migration",
        inputs={"change": delta.summary, "risk": compat.summary},
        output_schema=Note,
    )
    """
    params: JsonObject = {"schema": {"old": "total INT", "new": "total TEXT"}}
    answers: dict[str, JsonObject] = {
        "old": {"text": "INT"},
        "new": {"text": "TEXT"},
        "delta": {"field": "total"},
        "compat": {"text": "breaking"},
        "migration": {"text": "cast total to TEXT"},
    }

    result = await scenario.execute(body, params, answers)

    assert scenario.prompts["old"] == {"ddl": "total INT"}
    assert scenario.prompts["delta"] == {
        "before": answers["old"],
        "after": answers["new"],
    }
    assert scenario.prompts["compat"] == {"column": "total", "type": "TEXT"}
    assert scenario.prompts["migration"] == {
        "change": answers["delta"],
        "risk": answers["compat"],
    }
    assert result == answers["migration"]


@pytest.mark.asyncio
async def test_g42_language_checks_coverage_and_customer_totals(
    scenario: Scenario,
) -> None:
    body = """
    en = node.agent(
        "en",
        harness="codex",
        prompt="en",
        inputs={"messages": "$params"},
        output_schema=Batch,
    )
    es = node.agent(
        "es",
        harness="codex",
        prompt="es",
        inputs={"messages": "$params"},
        output_schema=Batch,
    )
    ru = node.agent(
        "ru",
        harness="codex",
        prompt="ru",
        inputs={"messages": "$params"},
        output_schema=Batch,
    )
    english = node.agent(
        "english",
        harness="codex",
        prompt="english",
        inputs={"draft": en.summary},
        output_schema=Batch,
    )
    spanish = node.agent(
        "spanish",
        harness="codex",
        prompt="spanish",
        inputs={"draft": es.summary},
        output_schema=Batch,
    )
    russian = node.agent(
        "russian",
        harness="codex",
        prompt="russian",
        inputs={"draft": ru.summary},
        output_schema=Batch,
    )
    combine = node.transform(
        "combine",
        op="merge",
        inputs={
            "reference": select("$params", "messages"),
            "en": select(english.summary, "items"),
            "es": select(spanish.summary, "items"),
            "ru": select(russian.summary, "items"),
        },
        spec={
            "mode": "concat",
            "coverage": "reference",
            "group_count": "language",
            "distinct_count": "customer_id",
        },
        output_schema={"type": "object"},
    )
    totals = node.transform(
        "totals",
        op="project",
        inputs={"result": combine.output},
        spec={
            "customers": "result.distinct_count",
            "counts": "result.group_count",
            "messages": "result.items",
        },
        output_schema={"type": "object"},
    )
    """
    rows: list[JsonValue] = [
        {"id": "M1", "customer_id": "C1", "language": "en"},
        {"id": "M2", "customer_id": "C2", "language": "es"},
        {"id": "M3", "customer_id": "C3", "language": "ru"},
        {"id": "M4", "customer_id": "C1", "language": "en"},
    ]
    en: JsonObject = {"items": [rows[0], rows[3]]}
    es: JsonObject = {"items": [rows[1]]}
    ru: JsonObject = {"items": [rows[2]]}
    answers = {
        "en": en,
        "english": en,
        "es": es,
        "spanish": es,
        "ru": ru,
        "russian": ru,
    }

    result = await scenario.execute(body, {"messages": rows}, answers)

    assert result == {
        "customers": 3,
        "counts": {"en": 2, "es": 1, "ru": 1},
        "messages": [rows[0], rows[3], rows[1], rows[2]],
    }
    assert scenario.prompts["russian"] == {"draft": ru}


@pytest.mark.asyncio
async def test_g43_static_split_and_exactly_once_merge(scenario: Scenario) -> None:
    body = """
    split = node.transform(
        "split",
        op="project",
        inputs={"data": "$params"},
        spec={"ids": "data.ids"},
        output_schema=Ids,
    )
    c = node.agent(
        "c",
        harness="codex",
        prompt="c",
        inputs={"batch": split.output},
        output_schema=Ids,
    )
    b = node.agent(
        "b",
        harness="codex",
        prompt="b",
        inputs={"batch": split.output},
        output_schema=Ids,
    )
    a = node.agent(
        "a",
        harness="codex",
        prompt="a",
        inputs={"batch": split.output},
        output_schema=Ids,
    )
    merge = node.transform(
        "merge",
        op="merge",
        inputs={
            "expected": select(split.output, "ids"),
            "first": select(a.summary, "ids"),
            "second": select(b.summary, "ids"),
            "third": select(c.summary, "ids"),
        },
        spec={"mode": "union", "coverage": "expected", "field": "ids"},
        output_schema=Ids,
    )
    branch(
        "route",
        inputs={"batch": merge.output, "original": split.output},
        when="size(inputs.batch.ids) == size(inputs.original.ids)",
        then=publish,
        otherwise=review,
    )
    publish = node.transform(
        "publish",
        op="project",
        inputs={"batch": merge.output},
        spec={"ids": "batch.ids"},
        output_schema=Ids,
    )
    review = node.transform(
        "review",
        op="project",
        inputs={"batch": merge.output},
        spec={"text": {"literal": "review"}},
        output_schema=Note,
    )
    """
    params: JsonObject = {"ids": ["A", "B", "C"]}
    answers: dict[str, JsonObject] = {
        "a": {"ids": ["A"]},
        "b": {"ids": ["B"]},
        "c": {"ids": ["C"]},
    }

    result = await scenario.execute(body, params, answers)
    states = scenario.states
    await scenario.execute(body, params, {**answers, "b": {"ids": ["A"]}}, fails=True)
    duplicate = scenario.states
    await scenario.execute(body, params, {**answers, "b": {"ids": []}}, fails=True)

    assert result == params
    assert states["review"] == "skipped"
    for failed in (duplicate, scenario.states):
        assert failed["merge"] == "failed"
        assert failed["publish"] == failed["review"] == "upstream_failed"


@pytest.mark.asyncio
async def test_g44_winner_and_tie_use_declared_candidate_order(
    scenario: Scenario,
) -> None:
    body = """
    sample = node.agent(
        "sample",
        harness="codex",
        prompt="sample",
        inputs={"question": "$params"},
        output_schema=Note,
    )
    a = node.agent(
        "a",
        harness="codex",
        prompt="a",
        inputs={"task": sample.summary},
        output_schema=Note,
    )
    b = node.agent(
        "b",
        harness="codex",
        prompt="b",
        inputs={"task": sample.summary},
        output_schema=Note,
    )
    assess_b = node.agent(
        "assess_b",
        harness="codex",
        prompt="assess_b",
        inputs={"task": sample.summary, "answer": b.summary},
        output_schema=Score,
    )
    assess_a = node.agent(
        "assess_a",
        harness="codex",
        prompt="assess_a",
        inputs={"task": sample.summary, "answer": a.summary},
        output_schema=Score,
    )
    best = node.transform(
        "best",
        op="compare",
        inputs={"fast": assess_a.summary, "exact": assess_b.summary},
        spec={"mode": "winner"},
        output_schema=Winner,
    )
    branch(
        "route",
        inputs={"choice": best.output},
        when="inputs.choice.winner == 'fast'",
        then=why_a,
        otherwise=why_b,
    )
    why_a = node.agent(
        "why_a",
        harness="codex",
        prompt="why_a",
        inputs={"selection": best.output, "answer": a.summary},
        output_schema=Note,
    )
    why_b = node.agent(
        "why_b",
        harness="codex",
        prompt="why_b",
        inputs={"selection": best.output, "answer": b.summary},
        output_schema=Note,
    )
    """
    answers: dict[str, JsonObject] = {
        "sample": {"text": "2 + 2"},
        "a": {"text": "3"},
        "b": {"text": "4"},
        "assess_a": {"score": 0},
        "assess_b": {"score": 1},
        "why_b": {"text": "exact is correct"},
    }
    tie: dict[str, JsonObject] = {
        **answers,
        "a": {"text": "4"},
        "assess_a": {"score": 1},
        "why_a": {"text": "fast ties"},
    }

    exact = await scenario.execute(body, {}, answers)
    prompts = dict(scenario.prompts)
    fast = await scenario.execute(body, {}, tie)

    assert exact == answers["why_b"]
    assert prompts["assess_b"] == {"task": answers["sample"], "answer": answers["b"]}
    assert "why_a" not in prompts
    assert prompts["why_b"]["selection"] == {"winner": "exact", "score": 1}
    assert fast == tie["why_a"]
    assert scenario.prompts["why_a"]["selection"] == {"winner": "fast", "score": 1}
    assert "why_b" not in scenario.prompts


@pytest.mark.asyncio
async def test_projection_distinguishes_null_missing_and_invalid_schema(
    scenario: Scenario,
) -> None:
    body = """
    copy = node.command(
        "copy",
        op="project",
        inputs={"source":select("$params", "entry.value")},
        spec={"text":"source"},
        output_schema={"type":"object"},
    )
    """
    strict = body.replace('{"type":"object"}', "Note")
    explicit: JsonObject = {"entry": {"value": None}}

    result = await scenario.execute(body, explicit, {})
    await scenario.execute(body, {"entry": {}}, {}, fails=True)
    missing = scenario.states
    await scenario.execute(strict, explicit, {}, fails=True)

    assert result == {"text": None}
    assert missing == scenario.states == {"copy": "failed"}


def test_dag_rejects_invalid_references_and_control_edges(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    first = (
        '    a = node.agent("a", harness="codex", prompt="first", '
        'inputs={"x":"$params"}, output_schema=Note)\n'
    )
    second = (
        '    b = node.agent("b", harness="codex", prompt="second", '
        'inputs={"x":a.summary}, output_schema=Note)\n'
    )
    command = (
        '    b = node.transform("b", op="merge", inputs={"x":a.summary}, '
        'spec={"mode":"union"}, output_schema=Ids)\n'
    )
    cases = [
        (second.replace("a.summary", "absent.summary"), "DSL003", "Unknown producer"),
        (second.replace("a.summary", "a.session"), "DSL003", "Unknown output"),
        (
            second.replace("a.summary", 'select(a.summary, "bad.key")'),
            "DSL003",
            "Unknown field",
        ),
        (
            second.replace("a.summary", 'select(a.summary, "text.child")'),
            "DSL003",
            "Expected an object",
        ),
        (
            second.replace("a.summary", 'select(a.summary, "a..b")'),
            "DSL003",
            "dotted object",
        ),
        (
            second.replace("a.summary", 'optional("$params")'),
            "DSL003",
            "cannot be optional",
        ),
        (
            second.replace("a.summary", "optional(a.summary)"),
            "IR028",
            "branch alternatives",
        ),
        (second.replace("b = ", "a = "), "DSL016", "distinct local name"),
        (second.replace('"b"', '"a"'), "DSL003", "distinct"),
        (
            second.replace("output_schema=", 'trigger_rule="all_done", output_schema='),
            "DSL016",
            "all_success",
        ),
        (command, "IR028", "Expected array"),
        (command.replace('"merge"', '"shell"'), "DSL003", "project, merge or compare"),
        (command.replace('"mode":', '"cmd":"echo", "mode":'), "DSL003", "Unsupported"),
    ]

    for body, code, expected in cases:
        path.write_text(HEADER + first + body)

        result = compile_graph(path)

        assert isinstance(result, CompileFindings), body
        finding = result.diagnostics.errors[0]
        assert finding.code == code, finding
        assert expected in finding.message
        assert finding.location is not None
        assert finding.location.line == len(HEADER.splitlines()) + 2

    cycle = first.replace('"$params"', "b.summary") + second
    oversized = "".join(f'    n{i} = branch("n{i}")\n' for i in range(33))
    for source, expected, line in (
        (HEADER + cycle, "cyclic dependency", len(HEADER.splitlines()) + 2),
        (HEADER + oversized, "at most 32", len(HEADER.splitlines()) + 33),
        ("import os\n" + HEADER + first, "supported unaliased", 1),
    ):
        path.write_text(source)

        result = compile_graph(path)

        assert isinstance(result, CompileFindings)
        finding = result.diagnostics.errors[0]
        assert expected in finding.message
        assert finding.location is not None
        assert finding.location.line == line


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling", [False, True])
async def test_transform_branch_preserves_cel_limit_reason_and_topology_ports(
    scenario: Scenario,
    sibling: bool,
) -> None:
    body = """
    seed = node.transform(
        "seed", op="project", inputs={"p":"$params"},
        spec={"ids":"p.ids"}, output_schema=Ids,
    )
    branch(
        "route", inputs={"source":seed.output, "values":select(seed.output, "ids")},
        cases=[
            ("size(inputs.values) == 1", single),
            ("size(inputs.source.ids) == 0", empty),
        ],
        default=many,
    )
    single = node.transform(
        "single", op="project", inputs={"x":seed.output},
        spec={"ids":"x.ids"}, output_schema=Ids,
    )
    empty = node.transform(
        "empty", op="project", inputs={"x":seed.output},
        spec={"ids":"x.ids"}, output_schema=Ids,
    )
    many = node.transform(
        "many", op="project", inputs={"x":seed.output},
        spec={"ids":"x.ids"}, output_schema=Ids,
    )
    """
    expected = {
        "seed": "succeeded",
        "route": "failed",
        "single": "upstream_failed",
        "empty": "upstream_failed",
        "many": "upstream_failed",
    }
    if sibling:
        body += """
    archive = node.transform(
        "archive", op="project", inputs={"x":seed.output},
        spec={"ids":"x.ids"}, output_schema=Ids,
    )
    """
        expected["archive"] = "succeeded"
    params: JsonObject = {"ids": ["A" for _ in range(257)]}

    await scenario.execute(body, params, {}, fails=True)
    history = (
        await scenario.client.list_run_events("default", scenario.run_id)
    ).response
    topology = (
        await scenario.client.get_graph_topology(
            "default", "workflow", graph_version=scenario.version
        )
    ).response

    assert [
        (item.kind, item.node_path, item.reason)
        for item in history.items
        if item.kind.endswith(".failed")
    ] == [
        ("run.failed", None, "cel_bound_exceeded"),
        ("node.failed", "route", "cel_bound_exceeded"),
    ]
    assert {edge.input for edge in topology.root.edges if edge.target == "route"} == {
        "source",
        "values",
    }
    assert all(
        edge.input is None for edge in topology.root.edges if edge.source == "route"
    )
    assert scenario.states == expected


@pytest.mark.asyncio
async def test_pi_branch_consumes_named_agent_and_transform_outputs(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    body = """
    classify = node.agent(
        "classify", harness="pi", prompt="classify", inputs={"ticket":"$params"},
        output={"decision":StructuredOutput}, output_schema=Note,
    )
    branch(
        "route", inputs={"result":classify.decision},
        when="inputs.result.text == 'accept'", then=accepted, otherwise=declined,
    )
    accepted = node.transform(
        "accepted", op="project", inputs={"p":"$params"},
        spec={"text":"p.text"}, output_schema=Note,
    )
    declined = node.transform(
        "declined", op="project", inputs={"p":"$params"},
        spec={"text":{"literal":"declined"}}, output_schema=Note,
    )
    audit = node.agent(
        "audit", harness="pi", prompt="audit", trigger_rule="one_success",
        inputs={"a":optional(accepted.output),"b":optional(declined.output)},
        output_schema=Note,
    )
    """
    params: JsonObject = {"text": "ticket"}
    answers: dict[str, JsonObject] = {
        "classify": {"text": "accept"},
        "audit": {"text": "verified"},
    }
    mixed = storage_dir / "mixed.py"
    mixed.write_text(HEADER + body.replace('harness="pi"', 'harness="codex"', 1))
    compiled = compile_graph(mixed)
    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)

    mismatches = {
        harness: [
            issue.path
            for issue in check_deployment_document(
                document,
                DeploymentSelection(harness, UNENFORCED, personal=True),
                DEFAULT_POLICY,
            ).diagnostics.errors
            if issue.code == "IR018"
        ]
        for harness in ("codex", "pi")
    }
    async with running_scenario(
        storage_dir, api_capture, preparer, harness="pi"
    ) as active:
        result = await active.execute(body, params, answers)

    assert mismatches == {
        "codex": [("graph", "nodes", "audit", "config", "harness")],
        "pi": [("graph", "nodes", "classify", "config", "harness")],
    }
    assert result == answers["audit"]
    assert active.prompts == {"classify": {"ticket": params}, "audit": {"a": params}}
    assert active.states["declined"] == "skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_restart_replays_named_versions_and_rejects_changed_binding(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
) -> None:
    body = """
    tags = node.agent(
        "tags", harness="codex", prompt="tags", inputs={"rows": "$params"},
        output={"batch":StructuredOutput}, output_schema=Batch,
    )
    unique = node.transform(
        "unique", op="merge", inputs={"rows":select(tags.batch, "items")},
        spec={"mode":"concat","dedup_by":"customer_id"},output_schema=Batch,
    )
    """.replace('harness="codex"', f'harness="{harness}"')
    first: JsonObject = {"id": "M1", "language": "es", "customer_id": "C1"}
    second: JsonObject = {"id": "M2", "language": "ru", "customer_id": "C1"}
    async with running_scenario(
        storage_dir, api_capture, preparer, harness=harness
    ) as active:
        result = await active.execute(body, {}, {"tags": {"items": [first, second]}})
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    restored = await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    reader = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = reader.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", active.credential, asgi_app=app) as client,
        ):
            await reader.recover()
            replay = (await client.get_run_result("default", active.run_id)).response
            async with database.transaction() as writer:
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == active.run_id[4:],
                        node_instance.c.node_path == "unique",
                    )
                    .values(consumed_versions={})
                )

            assert restored.cli_credential is None
            assert replay.output == result == {"items": [first]}
            assert [row.model for row in replay.usage] == [
                PI_MODEL if harness == "pi" else "fixture"
            ]
            await no_result(client, active.run_id, 503)
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_feedback_report_can_feed_a_typed_transform(scenario: Scenario) -> None:
    body = """
    left = node.agent(
        "left", harness="codex", prompt="left", inputs={"issue":"$params"},
        output_schema=Ids,
    )
    right = node.agent(
        "right", harness="codex", prompt="right", inputs={"issue":"$params"},
        output_schema=Ids,
    )
    compare = node.command(
        "compare", cmd=["python","-m","kora.standalone.feedback_report"],
        inputs={"data":"$params","left":left.summary,"right":right.summary},
        output={"report": StructuredOutput}, output_file="report.json",
    )
    result = node.transform(
        "result", op="project", inputs={"c":compare.report},
        spec={"ids":"c.both"}, output_schema=Ids,
    )
    """
    params: JsonObject = {"items": [{"id": "B"}, {"id": "A"}], "request": "find"}
    matches: JsonObject = {"ids": ["A", "B"]}

    output = await scenario.execute(body, params, {"left": matches, "right": matches})

    assert output == {"ids": ["B", "A"]}


@pytest.mark.asyncio
async def test_group_targets_and_transitive_skip_preserve_completed_sinks(
    scenario: Scenario,
) -> None:
    body = """
    find = node.transform(
        "find", op="project", inputs={"p":"$params"},
        spec={"ids":"p.ids"}, output_schema=Ids,
    )
    branch(
        "choose", inputs={"m":find.output}, when="size(inputs.m.ids) == 1",
        then=(link, witness), otherwise=review,
    )
    link = node.transform(
        "link", op="project", inputs={"m":find.output},
        spec={"text":{"literal":"linked"}}, output_schema=Note,
    )
    witness = node.transform(
        "witness", op="project", inputs={"m":find.output},
        spec={"text":{"literal":"observed"}}, output_schema=Note,
    )
    review = node.transform(
        "review", op="project", inputs={"m":find.output},
        spec={"text":{"literal":"reviewed"}}, output_schema=Note,
    )
    confirm = node.transform(
        "confirm", op="project", inputs={"r":review.output},
        spec={"text":"r.text"}, output_schema=Note,
    )
    audit = node.transform(
        "audit", op="project", trigger_rule="one_success",
        inputs={"a":optional(select(link.output,"text")), "b":optional(confirm.output)},
        spec={"text":{"coalesce":["a","b.text"]}}, output_schema=Note,
    )
    """

    output = await scenario.execute(body, {"ids": ["A"]}, {})

    assert output == {"text": "linked"}
    assert scenario.states["audit"] == scenario.states["witness"] == "succeeded"
    assert scenario.states["review"] == scenario.states["confirm"] == "skipped"


@pytest.mark.asyncio
async def test_nested_optional_join_skips_only_the_inactive_subtree(
    scenario: Scenario,
) -> None:
    body = """
    seed = node.transform(
        "seed", op="project", inputs={"p":"$params"},
        spec={"ids":"p.ids"}, output_schema=Ids,
    )
    branch(
        "outer", inputs={"s":seed.output}, when="size(inputs.s.ids) == 0",
        then=x, otherwise=inner,
    )
    inner = branch(
        "inner", inputs={"s":seed.output}, when="size(inputs.s.ids) == 1",
        then=y, otherwise=z,
    )
    x = node.transform(
        "x", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"x"}}, output_schema=Note,
    )
    y = node.transform(
        "y", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"y"}}, output_schema=Note,
    )
    z = node.transform(
        "z", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"z"}}, output_schema=Note,
    )
    yz = node.transform(
        "yz", op="project", inputs={"y":optional(y.output),"z":optional(z.output)},
        spec={"text":{"coalesce":["y.text","z.text"]}},
        trigger_rule="one_success", output_schema=Note,
    )
    final = node.transform(
        "final", op="project", inputs={"x":optional(x.output),"yz":optional(yz.output)},
        spec={"text":{"coalesce":["x.text","yz.text"]}},
        trigger_rule="one_success", output_schema=Note,
    )
    """

    first = await scenario.execute(body, {"ids": []}, {})
    skipped = scenario.states
    second = await scenario.execute(body, {"ids": ["a"]}, {})
    third = await scenario.execute(body, {"ids": ["a", "b"]}, {})

    assert [first, second, third] == [{"text": name} for name in "xyz"]
    assert all(skipped[name] == "skipped" for name in ("inner", "y", "z", "yz"))
    assert scenario.states["yz"] == scenario.states["final"] == "succeeded"


@pytest.mark.asyncio
async def test_branch_aliases_share_one_verified_read_before_writer(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    aliases = ", ".join(
        f'"{port}{index}": {port}.output'
        for port in ("first", "second")
        for index in range(16)
    )
    body = """
    first = node.transform(
        "first", op="project", inputs={"p":"$params"},
        spec={"text":"p.text"}, output_schema=Note,
    )
    second = node.transform(
        "second", op="project", inputs={"f":first.output},
        spec={"text":"f.text"}, output_schema=Note,
    )
    branch(
        "test", inputs={ALIASES}, when="inputs.first0.text == inputs.second15.text",
        then=link, otherwise=review,
    )
    link = node.transform(
        "link", op="project", inputs={"s":second.output},
        spec={"text":{"literal":"ok"}}, output_schema=Note,
    )
    review = node.transform(
        "review", op="project", inputs={"s":second.output},
        spec={"text":{"literal":"review"}}, output_schema=Note,
    )
    """.replace("ALIASES", aliases)
    reads: list[str] = []
    observed: list[tuple[int, int]] = []

    class MeasuredStorage(AgentArtifacts):
        async def read(
            self,
            ctx: ProtocolContext,
            *,
            storage_ref: str,
            size: int,
            payload_digest: str,
            type_name: str,
        ) -> JsonObject:
            if type_name == "StructuredOutput":
                reads.append(storage_ref)
            return await super().read(
                ctx,
                storage_ref=storage_ref,
                size=size,
                payload_digest=payload_digest,
                type_name=type_name,
            )

    class MeasuredRecords(AgentRecords):
        async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
            reads.clear()
            return await super().prepare_report(claim)

        async def publish(
            self,
            connection: AsyncConnection,
            claim: WorkerClaim,
            artifacts: tuple[AgentArtifact, AgentArtifact],
            *,
            source_binding_digest: str,
        ) -> None:
            if claim.node_path == "second":
                before = len(reads)
                writer_transaction(connection).before_commit(
                    lambda: observed.append((before, len(reads) - before))
                )
            await super().publish(
                connection,
                claim,
                artifacts,
                source_binding_digest=source_binding_digest,
            )

    async with running_scenario(
        storage_dir,
        api_capture,
        preparer,
        records=MeasuredRecords,
        storage=MeasuredStorage,
    ) as scenario:
        output = await scenario.execute(body, {"text": "value"}, {})

    assert output == {"text": "ok"}
    assert observed == [(1, 0)]


@pytest.mark.asyncio
async def test_reopen_legacy_single_parameter_requests(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    class LegacyInputs(NamedInputs):
        def rendered(self, prompt: str) -> str:
            return (
                prompt
                + "\n\nInput data (JSON)\n"
                + canonical_bytes(self.params).decode()
            )

    class LegacyRecords(AgentRecords):
        async def prepare_draft(
            self, claim: WorkerClaim, descriptor: ClaimRequestDescriptor | None = None
        ) -> tuple[PersonalDraft | NamedInputs | None, SummarySource | None]:
            inputs, source = await super().prepare_draft(claim, descriptor)
            assert isinstance(inputs, NamedInputs)
            ((name, binding),) = inputs.bindings.items()
            assert isinstance(binding, dict)
            return LegacyInputs(
                inputs.run_id,
                inputs.graph_version_id,
                inputs.node_path,
                inputs.params,
                inputs.bindings,
                [{"name": name, **binding}],
                inputs.values,
            ), source

    params: JsonObject = {"text": "ticket"}
    answer: JsonObject = {"text": "accepted"}
    requests: list[str] = []
    prompts: list[JsonObject] = []
    async with running_scenario(
        storage_dir, api_capture, preparer, records=LegacyRecords
    ) as active:
        active.answers["triage"] = answer
        for name, trigger in (("tickets", ""), ("data", 'trigger_rule="all_success",')):
            active.path.write_text(
                HEADER
                + '    triage = node.agent("triage", harness="codex", prompt="triage", '
                + f'inputs={{"{name}":"$params"}}, {trigger} output_schema=Note)\n'
            )
            compiled = compile_graph(active.path)
            assert isinstance(compiled, CompiledGraph)
            deploy = DeployRequest(
                graph="workflow", ir=OpaqueObject(compiled.document), resources=()
            )
            version = (await active.client.deploy("default", deploy)).response
            trigger_request = TriggerRequest(
                params=OpaqueObject(params), graph_version=version.graph_version_id
            )
            accepted = (
                await active.client.trigger(
                    "default", "workflow", trigger_request, f"legacy-{name}"
                )
            ).response
            assert isinstance(accepted, AcceptedRun)
            async with asyncio.timeout(90):
                await active.delivered.get()
            requests.append(accepted.run_id)
            prompts.append(active.prompts["triage"])
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    service = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", active.credential, asgi_app=app) as client,
        ):
            await service.recover()
            results = [
                (await client.get_run_result("default", run_id)).response.output
                for run_id in requests
            ]
            async with database.transaction() as writer:
                await writer.execute(
                    update(node_instance)
                    .where(node_instance.c.run_id == requests[0][4:])
                    .values(consumed_versions={"tickets": "unexpected"})
                )

            await no_result(client, requests[0], 503)

            assert prompts == [params, params]
            assert results == [answer, answer]
    finally:
        await database.close_sqlite_serving()


def test_feedback_report_does_not_hide_trailing_statements(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    source = (
        Path(__file__).resolve().parents[2] / "examples/weekly-report/graph.py"
    ).read_text()
    agent = (
        '    extra = node.agent("extra", harness="codex", prompt="extra", '
        'inputs={"invalid":absent.summary}, output_schema={"type":"object"})\n'
    )
    review = '    node.human_input("review", result=classify, question="Review?")\n'
    first = agent.replace("absent.summary", "classify.summary")
    second = agent.replace("extra", "verify").replace("absent.summary", "extra.summary")
    path.write_text(source + first + second)
    invalid = [
        (review + agent, "two-step Inbox", 1),
        (agent, "Unknown producer", 1),
        ('    n = node.agent("n")\n' * 31, "at most 32", 31),
    ]
    paths = [tmp_path / f"invalid{index}.py" for index in range(len(invalid))]
    for example, (suffix, _, _) in zip(paths, invalid, strict=True):
        example.write_text(source + suffix)

    complete = compile_graph(path)
    findings = [compile_graph(example) for example in paths]

    assert isinstance(complete, CompiledGraph)
    assert child(complete.document, "graph", "nodes").keys() == {
        "triage",
        "rank",
        "extra",
        "verify",
    }
    for compiled, (_, expected, offset) in zip(findings, invalid, strict=True):
        assert isinstance(compiled, CompileFindings)
        finding = compiled.diagnostics.errors[0]
        assert expected in finding.message
        assert finding.location is not None
        assert finding.location.line == len(source.splitlines()) + offset


@pytest.mark.asyncio
async def test_feedback_accepts_a_chain_with_a_terminal_report(
    scenario: Scenario,
) -> None:
    body = """
    first = node.agent(
        "first", harness="codex", prompt="first",
        inputs={"query":"$params"}, output_schema=Ids,
    )
    check = node.agent(
        "check", harness="codex", prompt="check",
        inputs={"draft":first.summary}, output_schema=Ids,
    )
    link = node.command(
        "link", cmd=["python","-m","kora.standalone.feedback_report"],
        inputs={"data":"$params","matches":check.summary},
        output={"report": StructuredOutput}, output_file="report.json",
    )
    """
    params: JsonObject = {"items": [{"id": "B"}, {"id": "A"}], "request": "find"}
    matches: JsonObject = {"ids": ["A"]}

    result = await scenario.execute(body, params, {"first": matches, "check": matches})

    assert result == {"selected": ["A"]}
    assert scenario.prompts["check"] == {"draft": matches}


def test_rejects_impossible_branch_dependencies_and_empty_routes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    start = """
    seed = node.transform("seed", op="project", inputs={"p":"$params"},
        spec={"text":"p.text"}, output_schema=Note)
    branch("outer", inputs={"s":seed.output}, when="inputs.s.text == 'link'",
        then=link, otherwise=review)
    review = node.transform("review", op="project", inputs={"r":seed.output},
        spec={"text":"r.text"}, output_schema=Note)
    link = node.transform("link", op="project", inputs={"x":review.output},
        spec={"text":"x.text"}, output_schema=Note)
    """
    other = """
    branch("inner", inputs={"s":seed.output}, when="inputs.s.text == 'publish'",
        then=publish, otherwise=wait)
    publish = node.transform("publish", op="project", inputs={"s":seed.output},
        spec={"text":"s.text"}, output_schema=Note)
    wait = node.transform("wait", op="project", inputs={"s":review.output},
        spec={"text":"s.text"}, output_schema=Note)
    """
    empty = start.replace("review.output", "publish.output") + other
    for body, expected in ((start, "Mandatory inputs"), (empty, "completed data sink")):
        path.write_text(HEADER + body)

        compiled = compile_graph(path)

        assert isinstance(compiled, CompileFindings)
        finding = compiled.diagnostics.errors[0]
        assert finding.code == "IR028"
        assert expected in finding.message


def test_operation_type_checks_apply_to_source_and_direct_ir(tmp_path: Path) -> None:
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    prefix = (
        HEADER
        + """
    rows = node.agent("rows", harness="codex", prompt="rows",
        inputs={"x":"$params"}, output_schema=Batch)
    score = node.agent("score", harness="codex", prompt="score",
        inputs={"x":"$params"}, output_schema=Score)
    """
    )
    array = 'select(rows.summary, "items")'
    rows = '{"a":' + array + ', "b":' + array + "}"
    scores = '{"a":score.summary,"b":score.summary}'
    prefix_array = (
        '{"type":"object","properties":{"values":{"type":"array",'
        '"prefixItems":[{"type":"string"}],"items":{"type":"integer"}}}}'
    )
    closed = prefix_array.replace('{"type":"integer"}', "False")
    cases: list[tuple[str, str, str, JsonObject, JsonObject]] = [
        (
            "project",
            rows,
            prefix_array,
            {"values": {"literal": ["good", 3]}},
            {"values": {"literal": [33, 3]}},
        ),
        (
            "project",
            rows,
            prefix_array,
            {"values": {"literal": ["good", 3]}},
            {"values": {"literal": ["good", "bad"]}},
        ),
        (
            "project",
            rows,
            closed,
            {"values": {"literal": ["good"]}},
            {"values": {"literal": ["good", 3]}},
        ),
        (
            "project",
            rows,
            "Note",
            {"text": {"literal": "valid"}},
            {"text": {"literal": 33}},
        ),
        (
            "project",
            rows,
            "Score",
            {"score": {"literal": 1}},
            {"score": {"literal": True}},
        ),
        ("merge", rows, "Batch", {"mode": "concat"}, {"field": "unknown"}),
        ("merge", rows, "Batch", {"mode": "union"}, {"dedup_by": "typo_id"}),
        ("merge", rows, "Batch", {"mode": "union", "coverage": "b"}, {"id": "missing"}),
        ("compare", rows, "Comparison", {"mode": "sets"}, {"id": "absent"}),
        ("compare", scores, "Winner", {"mode": "winner"}, {"score": "typo"}),
    ]
    for key in ("group_count", "distinct_count"):
        cases.append(
            ("merge", rows, '{"type":"object"}', {"mode": "concat"}, {key: "missing"})
        )
    examples: list[tuple[Path, GraphDocument, int]] = []
    for index, (op, bindings, output, valid, changes) in enumerate(cases):
        path = tmp_path / f"graph{index}.py"
        declaration = (
            prefix.rstrip()
            + "\n"
            + (
                f'    result = node.transform("result", op="{op}", inputs={bindings},\n'
                f"        output_schema={output},\n"
            )
        )
        path.write_text(declaration + f"        spec={valid!r})\n")
        baseline = compile_graph(path)
        assert isinstance(baseline, CompiledGraph), baseline
        invalid = valid | changes
        path.write_text(declaration + f"        spec={invalid!r})\n")
        raw = baseline.document
        child(raw, "graph", "nodes", "result")["config"] = builtin_config(
            op, ["a", "b"], invalid
        )
        examples.append(
            (path, GraphDocument.model_validate(raw), len(declaration.splitlines()) + 1)
        )

    results = [
        (
            compile_graph(path),
            check_deployment_document(document, personal, DEFAULT_POLICY),
            line,
        )
        for path, document, line in examples
    ]

    for compiled, checked, line in results:
        assert isinstance(compiled, CompileFindings)
        finding = compiled.diagnostics.errors[0]
        assert finding.code == "IR028"
        assert finding.location is not None
        assert finding.location.line == line
        assert not checked.deployable
        assert any(
            error.message == finding.message for error in checked.diagnostics.errors
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("early", "late"), [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("count", [1, 16])
async def test_two_slot_branch_consumes_sibling_published_after_staging(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    early: str,
    late: str,
    count: int,
) -> None:
    aliases = ", ".join(
        f'"{name}{index}": {name}.output'
        for name in ("a", "b")
        for index in range(count)
    )
    body = """
    a = node.transform(
        "a", op="project", inputs={"p":"$params"},
        spec={"text":"p.a"}, output_schema=Note,
    )
    b = node.transform(
        "b", op="project", inputs={"p":"$params"},
        spec={"text":"p.b"}, output_schema=Note,
    )
    branch(
        "route", inputs={ALIASES},
        when="inputs.a0.text == 'left' && inputs.b15.text == 'right'",
        then=link, otherwise=review,
    )
    link = node.transform(
        "link", op="project", inputs={"s":b.output},
        spec={"text":{"literal":"ok"}}, output_schema=Note,
    )
    review = node.transform(
        "review", op="project", inputs={"s":b.output},
        spec={"text":{"literal":"review"}}, output_schema=Note,
    )
    """.replace("ALIASES", aliases).replace("inputs.b15", f"inputs.b{count - 1}")
    ready = asyncio.Barrier(2)
    committed = asyncio.Event()
    prepared: set[str] = set()
    staged: dict[str, tuple[BranchValue, ...]] = {}
    transactions: list[WriterTransaction] = []
    publications: list[str] = []
    commits: list[str] = []
    loaded: list[str] = []

    class SimultaneousRecords(AgentRecords):
        async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
            request = await super().prepare_report(claim)
            name = claim.node_path
            if name in (early, late) and name in prepared:
                staged[name] = request.source.branch_values
                await ready.wait()
                if name == late:
                    await committed.wait()
            prepared.add(name)
            return request

        async def stage_branch_value(
            self, namespace: str, producer: str, artifact: AgentArtifact
        ) -> BranchValue:
            with pytest.raises(WriterTransactionError):
                transactions[-1].require_active()
            loaded.append(producer)
            return await super().stage_branch_value(namespace, producer, artifact)

        async def publish(
            self,
            connection: AsyncConnection,
            claim: WorkerClaim,
            artifacts: tuple[AgentArtifact, AgentArtifact],
            *,
            source_binding_digest: str,
        ) -> None:
            name = claim.node_path
            transaction = writer_transaction(connection)
            transactions.append(transaction)
            publications.append(name)
            transaction.before_commit(lambda: commits.append(name))
            if name == early:
                transaction.before_commit(committed.set)
            await super().publish(
                connection,
                claim,
                artifacts,
                source_binding_digest=source_binding_digest,
            )

    async with running_scenario(
        storage_dir, api_capture, preparer, records=SimultaneousRecords, slots=2
    ) as active:
        output = await active.execute(body, {"a": "left", "b": "right"}, {})
        async with active.database.read_transaction() as reader:
            stored_versions = await reader.scalar(
                select(node_instance.c.consumed_versions).where(
                    node_instance.c.run_id == active.run_id[4:],
                    node_instance.c.node_path == "route",
                )
            )

            outputs = {
                row.node_path: row.id
                for row in await reader.execute(
                    select(node_instance.c.node_path, artifact_version.c.id)
                    .join(
                        artifact_version,
                        artifact_version.c.node_instance_id == node_instance.c.id,
                    )
                    .where(
                        node_instance.c.run_id == active.run_id[4:],
                        artifact_version.c.output_name == "output",
                    )
                )
            }
        versions = parse_json_object(stored_versions)

    assert staged == {"a": (), "b": ()}
    assert publications == [early, late, late, "link"]
    assert commits == [early, late, "link"]
    assert loaded == [early]
    assert output == {"text": "ok"}
    assert active.states["route"] == "succeeded"
    assert active.states["review"] == "skipped"
    assert versions == {
        f"{name}{index}": outputs[name] for name in ("a", "b") for index in range(count)
    }


@pytest.mark.asyncio
async def test_reopen_original_feedback_and_weekly_report_trigger_rules(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    examples = Path(__file__).resolve().parents[2] / "examples"
    requests: list[str] = []
    observed: list[JsonObject] = []
    params: JsonObject = {
        "messages": [{"id": "M1", "customer_id": "C1", "text": "Late parcel"}]
    }
    answer: JsonObject = {"groups": [{"topic": "delivery", "message_ids": ["M1"]}]}
    weekly: JsonObject = {
        "topics": [{"topic": "delivery", "customers": 1, "message_ids": ["M1"]}]
    }
    tickets: JsonObject = {f"M{index}": "billing" for index in range(1, 5)}
    cases = (
        ("weekly-report", "one_success", params, answer),
        ("weekly-report", "none_failed_min_one_success", params, answer),
        ("feedback", "all_done", tickets, tickets),
        ("feedback", "none_failed", tickets, tickets),
    )
    async with running_scenario(storage_dir, api_capture, preparer) as active:
        for example, rule, inputs, response in cases:
            compiled = compile_graph(examples / example / "graph.py")
            assert isinstance(compiled, CompiledGraph)
            raw = compiled.document
            node = child(raw, "graph", "nodes", "triage")
            node["trigger_rule"] = rule
            prompt = str(child(node, "config")["prompt"]).splitlines()[0]
            active.answers[prompt] = response
            graph = example.replace("-", "_")
            deploy = DeployRequest(graph=graph, ir=OpaqueObject(raw), resources=())
            version = (await active.client.deploy("default", deploy)).response
            request = TriggerRequest(
                params=OpaqueObject(inputs), graph_version=version.graph_version_id
            )
            accepted = (
                await active.client.trigger(
                    "default", graph, request, f"original-{rule}"
                )
            ).response
            assert isinstance(accepted, AcceptedRun)
            async with asyncio.timeout(90):
                for _ in child(raw, "graph", "nodes"):
                    await active.delivered.get()
            requests.append(accepted.run_id)
            observed.append(active.prompts[prompt])
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    service = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", active.credential, asgi_app=app) as client,
        ):
            await service.recover()
            results = [
                (await client.get_run_result("default", run_id)).response.output
                for run_id in requests
            ]

            async with database.transaction() as writer:
                summary = await writer.scalar(
                    select(artifact_version.c.id).where(
                        artifact_version.c.run_id == requests[0][4:],
                        artifact_version.c.output_name == "summary",
                    )
                )
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == requests[0][4:],
                        node_instance.c.node_path == "rank",
                    )
                    .values(consumed_versions={"groups": summary})
                )
            await no_result(client, requests[0], 503)

            assert observed == [params, params, tickets, tickets]
            assert results == [weekly, weekly, tickets, tickets]
    finally:
        await database.close_sqlite_serving()


def test_legacy_trigger_admission_stays_separate_from_personal_dags() -> None:
    examples = Path(__file__).resolve().parents[2] / "examples"
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    team = DeploymentSelection("codex", UNENFORCED, team_agent=True)
    rules = (
        "all_success",
        "all_done",
        "none_failed",
        "one_success",
        "none_failed_min_one_success",
        "all_skipped",
        "one_failed",
    )
    documents: dict[tuple[str, str], GraphDocument] = {}
    for example in ("feedback", "weekly-report"):
        compiled = compile_graph(examples / example / "graph.py")
        assert isinstance(compiled, CompiledGraph)
        for rule in rules:
            raw = compiled.document
            child(raw, "graph", "nodes", "triage")["trigger_rule"] = rule
            documents[example, rule] = GraphDocument.model_validate(raw)

    local = {
        key: check_deployment_document(document, personal, DEFAULT_POLICY).deployable
        for key, document in documents.items()
    }
    shared = {
        key: check_deployment_document(document, team, DEFAULT_POLICY).deployable
        for key, document in documents.items()
    }

    assert local == dict.fromkeys(documents, True)
    assert shared == {key: key[0] == "feedback" for key in documents}


@pytest.mark.asyncio
async def test_literal_projection_respects_tuple_prefix_and_tail(
    scenario: Scenario,
) -> None:
    body = """
    pair = node.transform(
        "pair", op="project", inputs={"source":"$params"},
        spec={"values":{"literal":["good", 3]}},
        output_schema={
            "type":"object","required":["values"],"additionalProperties":False,
            "properties":{"values":{
                "type":"array","prefixItems":[{"type":"string"}],"items":{"type":"integer"}
            }}
        },
    )
    """

    result = await scenario.execute(body, {}, {})

    assert result == {"values": ["good", 3]}
