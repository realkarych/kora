import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from kora.cli.parameters import run_parameter_issue
from kora.errors import CompileIncomplete
from kora.graph import CompileFindings, compile_graph
from kora.ir.json import JsonObject
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output_json,
    same_descriptor,
)

HERE = Path(__file__).resolve().parent
REPOSITORY = 31
HEAD = "a" * 40
LABEL = "kora-fix"


@dataclass(frozen=True)
class CurrentIssue:
    app_id: int = 11
    installation_id: int = 21
    repository_id: int = REPOSITORY
    issue_id: int = 51
    number: int = 17
    open_issue: bool = True
    labeled_by: int = 41
    can_request: bool = True
    labels: tuple[str, ...] = (LABEL,)
    linked_attempt: tuple[int, int] = (61, 2)


@dataclass(frozen=True)
class FailedJob:
    repository_id: int = REPOSITORY
    run_id: int = 61
    attempt: int = 2
    head_sha: str = HEAD
    job: str = "e2e-checkout"
    conclusion: str = "failure"
    excerpt: str = (
        "FAILED tests/test_checkout.py::test_order_ready_banner - "
        "AssertionError: expected ready, got pending"
    )


def read_event(name: str) -> JsonObject:
    with (HERE / name).open("rb") as stream:
        event = parse_structured_output_json(stream.read(MAX_JSON_BYTES + 1)).value
    if not isinstance(event, dict):
        raise SystemExit("Expected a recorded event object.")
    return event


def current_failure(ci: FailedJob, expected_head: str = HEAD) -> bool:
    return (
        ci.repository_id == REPOSITORY
        and ci.head_sha == expected_head
        and ci.job == "e2e-checkout"
        and ci.conclusion == "failure"
    )


def issue_request(
    event: JsonObject, issue: CurrentIssue, ci: FailedJob, *, expected_head: str = HEAD
) -> JsonObject:
    if (
        (issue.app_id, issue.installation_id, issue.repository_id)
        != (11, 21, REPOSITORY)
        or not issue.can_request
        or not issue.open_issue
        or LABEL not in issue.labels
        or not current_failure(ci, expected_head)
        or issue.linked_attempt != (ci.run_id, ci.attempt)
    ):
        return {"outcome": "reject"}
    item = event.get("issue")
    if (
        not isinstance(item, dict)
        or "pull_request" in item
        or event.get("action") != "labeled"
        or not same_descriptor(event.get("installation"), {"id": issue.installation_id})
        or not same_descriptor(event.get("repository"), {"id": issue.repository_id})
        or not same_descriptor(
            event.get("sender"), {"id": issue.labeled_by, "type": "User"}
        )
        or not same_descriptor(event.get("label"), {"name": LABEL})
        or not same_descriptor(item.get("id"), issue.issue_id)
        or not same_descriptor(item.get("number"), issue.number)
        or item.get("state") != "open"
    ):
        return {"outcome": "reject"}
    return {
        "outcome": "propose_request",
        "repository_id": issue.repository_id,
        "issue_id": issue.issue_id,
        "actor_id": issue.labeled_by,
        "run_id": ci.run_id,
        "attempt": ci.attempt,
        "head_sha": ci.head_sha,
    }


def diagnosis(event: JsonObject, ci: FailedJob, ir: JsonObject) -> JsonObject:
    expected: JsonObject = {
        "repository_id": ci.repository_id,
        "run_id": ci.run_id,
        "attempt": ci.attempt,
        "head_sha": ci.head_sha,
        "job": ci.job,
        "conclusion": ci.conclusion,
    }
    if not current_failure(ci) or any(
        not same_descriptor(event.get(key), value) for key, value in expected.items()
    ):
        return {"outcome": "reject"}
    params: JsonObject = {"job": ci.job, "log": ci.excerpt}
    if not ci.excerpt.strip() or run_parameter_issue(ir, params) is not None:
        return {"outcome": "reject"}
    return {"outcome": "ci_decision", "params": params}


def main() -> None:
    github = read_event("github.json")
    signal = read_event("ci.json")
    compiled = compile_graph(HERE.parent / "ci-decision/graph.py")
    if isinstance(compiled, CompileFindings):
        raise SystemExit("Cannot compile ci-decision/graph.py.")
    ir = compiled.document
    graph = ir.get("graph")
    if (
        not isinstance(graph, dict)
        or graph.get("id") != "ci_decision"
        or graph.get("namespace") != "default"
    ):
        raise SystemExit("Expected default/ci_decision.")
    issue = CurrentIssue()
    ci = FailedJob()
    deliveries: dict[str, JsonObject] = {}
    requests: set[tuple[int, int]] = set()

    def deliver(delivery: str, event: JsonObject, result: JsonObject) -> JsonObject:
        if delivery in deliveries:
            same = same_descriptor(event, deliveries[delivery])
            return {"outcome": "replay" if same else "conflict"}
        if result["outcome"] != "reject":
            deliveries[delivery] = event
        if result["outcome"] == "propose_request":
            repository, ticket = result["repository_id"], result["issue_id"]
            if type(repository) is not int or type(ticket) is not int:
                raise SystemExit("Expected recorded incident IDs.")
            incident = (repository, ticket)
            if incident in requests:
                return {"outcome": "already_requested"}
            requests.add(incident)
        return result

    request = issue_request(github, issue, ci)
    changed = {**github, "action": "edited"}
    diagnostic = diagnosis(signal, ci, ir)
    rows = {
        "label": deliver("g1", github, request),
        "redelivery": deliver("g1", github, request),
        "changed_delivery": deliver("g1", changed, issue_request(changed, issue, ci)),
        "relabel": deliver("g2", github, issue_request(github, issue, ci)),
        "revoked": issue_request(github, replace(issue, can_request=False), ci),
        "closed": issue_request(github, replace(issue, open_issue=False), ci),
        "removed": issue_request(github, replace(issue, labels=()), ci),
        "unlinked": issue_request(github, replace(issue, linked_attempt=(61, 1)), ci),
        "wrong_app": issue_request(github, replace(issue, app_id=12), ci),
        "direct_ci": deliver("c1", signal, diagnostic),
        "ci_replay": deliver("c1", signal, diagnostic),
        "stale_ci": diagnosis(signal, replace(ci, attempt=3), ir),
    }
    sys.stdout.write(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    try:
        main()
    except (OSError, StructuredOutputValidationError, CompileIncomplete):
        raise SystemExit("Cannot read or verify the recorded examples.") from None
