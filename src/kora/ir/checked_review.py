from hashlib import sha256

from pydantic import MISSING

from kora.ir.agent_chain import agent_inputs, literal_agent_config
from kora.ir.document import GraphDocument
from kora.ir.feedback import REPORT_FILE
from kora.ir.inbox import InboxStep
from kora.ir.json import JsonObject
from kora.ir.structured_output import same_descriptor
from kora.ir.topology import AgentNode, HumanInputNode
from kora.ir.vcs_ref_json import canonical_bytes

RULE = "quote_in_input.v1"
SOURCE = "data.message"
QUOTE = "answer.quote"
ROUTE = "route_quote"
STOP = "manual_source_verification"
CONDITION = "inputs.proof.matched"
KINDS = {
    "classify": "agent",
    "quote_source": "command",
    ROUTE: "branch",
    "review": "human_input",
    STOP: "command",
}
TOPICS = ("billing", "delivery", "other")
ANSWER_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "enum": list(TOPICS)},
        "quote": {"type": "string", "minLength": 1, "maxLength": 160},
    },
    "required": ["topic", "quote"],
    "additionalProperties": False,
    "$schema": "https://json-schema.org/draft/2020-12/schema",
}
REPORT_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        "matched": {"type": "boolean"},
        "positions": {"type": "array", "items": {"type": "integer"}, "maxItems": 2},
        "run_id": {"type": "string"},
        "source": {"type": "string"},
        "source_digest": {"type": "string"},
        "summary_id": {"type": "string"},
        "summary_digest": {"type": "string"},
        "quote": {"type": "string"},
    },
    "required": [
        "matched",
        "positions",
        "run_id",
        "source",
        "source_digest",
        "summary_id",
        "summary_digest",
        "quote",
    ],
    "additionalProperties": False,
    "$schema": "https://json-schema.org/draft/2020-12/schema",
}


def valid_params(params: JsonObject) -> bool:
    properties = params.get("properties")
    if not isinstance(properties, dict) or not isinstance(
        message := properties.get("message"), dict
    ):
        return False
    expected: JsonObject = {"type": "string", "minLength": 1}
    if "description" in message:
        if not isinstance(message["description"], str):
            return False
        expected["description"] = message["description"]
    return same_descriptor(
        params,
        {
            "type": "object",
            "properties": {"message": expected},
            "required": ["message"],
            "additionalProperties": False,
        },
    )


def review_nodes(step: InboxStep) -> JsonObject:
    spec = canonical_bytes(
        {"ports": ["data", "answer"], "spec": {"source": SOURCE, "quote": QUOTE}}
    )
    terminal = canonical_bytes({"ports": ["proof"], "spec": {}})
    summary: JsonObject = {
        "type": "StructuredOutput",
        "from": "classify",
        "output": "summary",
    }
    proof: JsonObject = {
        "type": "StructuredOutput",
        "from": "quote_source",
        "output": "report",
    }
    return {
        "quote_source": {
            "kind": "command",
            "inputs": {**agent_inputs(None), "answer": summary},
            "config": {
                "cmd": ["kora-builtin", RULE, spec.decode()],
                "workspace": {"repo": "local"},
                "output_file": REPORT_FILE,
            },
            "outputs": {
                "result": {"type": "CommandResult"},
                "report": {"type": "StructuredOutput", "schema": REPORT_SCHEMA},
            },
        },
        ROUTE: {
            "kind": "branch",
            "inputs": {"proof": proof},
            "config": {
                "cases": [{"when": CONDITION, "to": ["review"]}],
                "else": [STOP],
            },
        },
        "review": {
            **step.declaration(),
            "inputs": {"result": summary, "evidence": proof},
            "depends_on": [ROUTE],
        },
        STOP: {
            "kind": "command",
            "inputs": {"proof": proof},
            "depends_on": [ROUTE],
            "config": {
                "cmd": ["kora-builtin", STOP + ".v1", terminal.decode()],
                "workspace": {"repo": "local"},
            },
            "outputs": {"result": {"type": "CommandResult"}},
        },
    }


def checked_review(document: GraphDocument) -> InboxStep | None:
    graph = document.graph
    if graph.nodes.keys() != KINDS.keys() or graph.id != "support_topic":
        return None
    agent = graph.nodes["classify"]
    review = graph.nodes["review"]
    if (
        not isinstance(agent, AgentNode)
        or not literal_agent_config(agent)
        or agent.config.harness != "codex"
        or agent.config.output_schema is MISSING
        or not same_descriptor(dict(agent.config.output_schema), ANSWER_SCHEMA)
        or not isinstance(review, HumanInputNode)
        or not isinstance(question := review.description, str)
        or not question.strip()
        or not question.isprintable()
        or len(question) > 512
        or graph.params is MISSING
        or not valid_params(dict(graph.params))
        or document.meta is MISSING
        or document.meta.source_digest is MISSING
        or document.unknown_root_key_count
    ):
        return None
    step = InboxStep("classify", "review", question)
    data = document.model_dump(mode="json", by_alias=True)
    if (
        set(data) != {"ir_version", "meta", "type_contracts", "graph", "runtime"}
        or set(data["meta"]) != {"compiler", "source_digest"}
        or data["ir_version"] != "1.0"
        or data["runtime"] != {"runtime": "local", "vcs": "git"}
        or data["type_contracts"]
        != {
            name: {"builtin_revision": "1"}
            for name in ("AgentSession", "StructuredOutput", "CommandResult")
        }
        or set(data["graph"])
        != {"nodes", "id", "namespace", "params", "triggers", "source"}
        or data["graph"]["triggers"] != [{"kind": "manual"}]
    ):
        return None
    nodes = data["graph"]["nodes"]
    producer = nodes.pop("classify")
    if (
        set(producer) != {"source", "kind", "inputs", "outputs", "config"}
        or producer["inputs"] != agent_inputs(None)
        or not same_descriptor(nodes, review_nodes(step))
    ):
        return None
    return step


class QuoteUnavailable(ValueError):
    pass


def digest(data: JsonObject) -> str:
    return sha256(canonical_bytes(data)).hexdigest()


def quote_report(
    params: JsonObject, answer: JsonObject, run_id: str, summary_id: str
) -> JsonObject:
    if (
        params.keys() != {"message"}
        or not isinstance(message := params["message"], str)
        or not message
        or answer.keys() != {"quote", "topic"}
        or answer["topic"] not in TOPICS
        or not isinstance(quote := answer["quote"], str)
        or not quote.strip()
        or len(quote) > 160
    ):
        raise QuoteUnavailable()
    start = message.find(quote)
    return {
        "matched": start >= 0,
        "positions": [] if start < 0 else [start, start + len(quote)],
        "run_id": "run_" + run_id,
        "source": "$params.message",
        "source_digest": digest(params),
        "summary_id": summary_id,
        "summary_digest": digest(answer),
        "quote": "classify.summary.quote",
    }
