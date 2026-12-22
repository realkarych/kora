import asyncio
import json
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from textwrap import dedent

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import MAX_CAPTURE_BYTES, Capture, captured
from kora.db.connection import Database
from kora.db.tables import node_instance, run
from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonValue
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import Level, LoggingSettings
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import DEFAULT_POLICY, preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import lifespan, storage_dir
from tests.api.test_compare_matches import no_result
from tests.api.test_report_scenario import recorded_service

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
    run_id: str = ""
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
            DeploymentSelection("codex", UNENFORCED, team_agent=True),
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
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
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
        storage_dir, database, clock, api_capture, reply, [], delivered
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

    assert result == facts
    assert len(versions) == 10
    previous = None
    for name in answers:
        assert scenario.prompts[name]["notes"] == facts
        if previous:
            assert scenario.prompts[name][previous] == answers[previous]
            edges = (
                await scenario.client.get_artifact_lineage(
                    "default", summaries[name], direction="upstream"
                )
            ).response.items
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
async def test_restart_replays_named_versions_and_rejects_changed_binding(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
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
    """
    first: JsonObject = {"id": "M1", "language": "es", "customer_id": "C1"}
    second: JsonObject = {"id": "M2", "language": "ru", "customer_id": "C1"}
    async with running_scenario(storage_dir, api_capture, preparer) as active:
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
