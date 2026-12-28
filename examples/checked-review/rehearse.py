import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple, Never

from pydantic import MISSING

from kora.errors import CompileIncomplete
from kora.graph import CompileFindings, compile_graph
from kora.ir.checked_review import STOP, QuoteUnavailable, checked_review, quote_report
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonValue
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output_json,
    same_descriptor,
)
from kora.ir.topology import AgentNode
from kora.models.eval_compare import MAX_CASES, Outcome, case_change

HERE = Path(__file__).resolve().parent
CI = HERE.parent / "ci-decision"
ACTIONS = {"1": "inspect_test", "2": "inspect_runner", "3": "get_upstream_log"}
CHARGE = "I was charged twice for delivery."
COURIER = "My order is paid for. The courier is three days late."
INVALID_CASES = (
    "Invalid cases.json. Provide a nonempty JSON array with unique object keys."
)


class Answer(NamedTuple):
    action: str
    quote: str


class Case(NamedTuple):
    job: str
    log: str
    expected: Answer
    a: Answer
    b: Answer


def compile_example(directory: Path) -> GraphDocument:
    result = compile_graph(directory / "graph.py")
    if isinstance(result, CompileFindings):
        raise SystemExit(f"Cannot compile {directory.name}/graph.py. Check the file.")
    return GraphDocument.model_validate(result.document)


def cancel() -> Never:
    sys.stderr.write("\nRehearsal cancelled. Nothing was saved.\n")
    raise SystemExit(130)


def choose(question: str, options: tuple[str, ...]) -> str:
    while True:
        choice = input(f"{question} [{' / '.join(options)} / q] ").strip().lower()
        if choice == "q":
            cancel()
        if choice in options:
            return choice
        sys.stdout.write("Invalid choice. Try again or type q to quit.\n")


def review(
    question: str,
    message: str,
    quote: str,
    expected_topic: str,
    guidance: str | None = None,
) -> None:
    answer: JsonObject = {"topic": "billing", "quote": quote}
    report = quote_report({"message": message}, answer, "rehearsal", "sample")
    label = "Recorded answer" if guidance else "Edited answer"
    sys.stdout.write(
        f"\nSource            {message}\n"
        f'{label:18}{answer["topic"]}, quoting "{quote}"\n'
    )
    match report["matched"], report["positions"]:
        case False, []:
            sys.stdout.write(
                f"Kora quote check  Quote absent. Stop at {STOP}.\n"
                "No review question. Check the original source before proceeding.\n"
            )
        case True, [int(start), int(end)] if guidance:
            sys.stdout.write(
                "Kora quote check  Exact match\n"
                f"                  {message[:start]}[{message[start:end]}]"
                f"{message[end:]}\n"
            )
            verdict = choose(question, ("accept", "reject"))
            sys.stdout.write(
                f"Your verdict      {verdict}\nGuide             {guidance}\n"
            )
        case _:
            raise QuoteUnavailable
    topic = answer["topic"]
    result = "match" if same_descriptor(topic, expected_topic) else "mismatch"
    sys.stdout.write(
        f"Topic check       {result} (expected {expected_topic}, got {topic})\n"
    )


def check_sample(
    value: JsonValue, schema: JsonObject, domain: SchemaDomain, location: str
) -> JsonObject:
    if not isinstance(value, dict):
        raise SystemExit(f"{location} must be a JSON object.")
    source = {
        "documents": [{"name": None, "schema": dict(schema)}],
        "constraints": [0],
        "metadata": None,
    }
    binding = (
        {"profile": domain.value, "limits": domain_limits(domain)}
        if domain is SchemaDomain.PARAMETERS
        else {"policy": domain.value, "parameters": domain_limits(domain)}
    )
    if validate_standard_schema(value, source, domain, binding).outcome != "valid":
        raise SystemExit(f"{location} failed the compiled schema check.")
    return value


def required_text(sample: JsonObject, field: str, location: str) -> str:
    value = sample.get(field)
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"{location}.{field} must be nonblank text.")
    return value


def ci_answer(value: JsonValue, schema: JsonObject, location: str) -> Answer:
    answer = check_sample(value, schema, SchemaDomain.OUTPUT, location)
    action = required_text(answer, "next_action", location)
    if action not in ACTIONS.values():
        raise SystemExit(f"{location}.next_action must be a menu action.")
    return Answer(action, required_text(answer, "quote", location))


def ci_cases(*, limit: int | None = None) -> tuple[list[Case], JsonObject]:
    graph = compile_example(CI).graph
    agent = graph.nodes.get("triage")
    if (
        graph.id != "ci_decision"
        or len(graph.nodes) != 1
        or graph.params is MISSING
        or not isinstance(agent, AgentNode)
        or agent.config.output_schema is MISSING
    ):
        raise SystemExit("Expected the typed ci_decision example.")
    try:
        with (CI / "cases.json").open("rb") as stream:
            data = parse_structured_output_json(stream.read(MAX_JSON_BYTES + 1)).value
    except StructuredOutputValidationError:
        raise SystemExit(INVALID_CASES) from None
    if not isinstance(data, list) or not data:
        raise SystemExit(INVALID_CASES)
    if limit is not None and len(data) > limit:
        raise SystemExit(f"Use at most {limit} CI cases.")
    schema = agent.config.output_schema
    cases: list[Case] = []
    references: dict[tuple[str, str], tuple[int, str]] = {}
    for number, case in enumerate(data, start=1):
        location = f"CI case {number}"
        if not isinstance(case, dict):
            raise SystemExit(f"{location} must be a JSON object.")
        params_location = f"{location}.params"
        params = check_sample(
            case.get("params"), graph.params, SchemaDomain.PARAMETERS, params_location
        )
        job = required_text(params, "job", params_location)
        log = required_text(params, "log", params_location)
        expected = ci_answer(case.get("expected"), schema, f"{location}.expected")
        first, action = references.setdefault((job, log), (number, expected.action))
        if expected.action != action:
            raise SystemExit(
                f"{location}.expected.next_action conflicts with case {first} "
                "for the same params."
            )
        if expected.quote not in log:
            raise SystemExit(f"{location}.expected.quote must come from the CI log.")
        a = ci_answer(case.get("A"), schema, f"{location}.A")
        b = ci_answer(case.get("B"), schema, f"{location}.B")
        cases.append(Case(job, log, expected, a, b))
    return cases, schema


def show_answer(
    version: str, answer: Answer, case: Case, *, hide_unmatched: bool = False
) -> Outcome:
    matches = same_descriptor(answer.action, case.expected.action)
    quoted = answer.quote in case.log
    quote = repr(answer.quote) if quoted or not hide_unmatched else "<withheld>"
    outcome = "pass" if matches and quoted else "fail"
    sys.stdout.write(
        f"{version}  {outcome}  {answer.action} "
        f"({'expected action' if matches else 'wrong action'})\n"
        f"         {quote} ({'in log' if quoted else 'absent from log'})\n"
    )
    return outcome


def show_ci_pairs(
    target: str, proposal: JsonObject | None
) -> Iterator[tuple[str, Outcome, Outcome]]:
    cases, schema = ci_cases(limit=MAX_CASES)
    jobs = {case.job for case in cases}
    if len(jobs) != len(cases) or len(jobs) < 2:
        raise SystemExit("Give the target and each control a distinct job.")
    if target not in jobs:
        raise SystemExit("Choose a target job from cases.json.")
    if proposal is None:
        answers = {case.job: case.b for case in cases}
    else:
        if proposal.keys() - jobs:
            raise SystemExit("Use only jobs in cases.json.")
        answers = {
            job: ci_answer(value, schema, f"Proposal for {job!r}")
            for job, value in proposal.items()
            if value is not None
        }
    source = "recorded" if proposal is None else "from stdin"
    sys.stdout.write(
        f"Offline CI exercise. A recorded, B {source}.\n"
        "Check the action and a literal quote from the same log.\n"
    )
    for case in cases:
        role = "Target" if case.job == target else "Control"
        sys.stdout.write(
            f"\n{role} {case.job!r}\nLog {case.log!r}\n"
            f"Expected {case.expected.action}, e.g. {case.expected.quote!r}\n"
        )
        baseline = show_answer("A", case.a, case)
        answer = answers.get(case.job)
        candidate: Outcome
        if answer is None:
            candidate = "missing"
            sys.stdout.write("B  missing\n")
        else:
            candidate = show_answer(
                "B", answer, case, hide_unmatched=proposal is not None
            )
        yield case.job, baseline, candidate


def main() -> None:
    step = checked_review(compile_example(HERE))
    if step is None:
        raise SystemExit("Expected the checked review example.")
    cases, _ = ci_cases()
    sys.stdout.write(
        "Offline rehearsal with synthetic recordings. Both graphs compiled.\n"
        "No runs, model calls, network traffic or server approvals. Nothing is saved.\n"
        "Type q to quit. Decide whether the topic fits the customer's problem.\n"
    )
    review(
        step.question,
        CHARGE,
        "charged twice",
        "billing",
        "Accept. The customer disputes a duplicate charge.",
    )
    review(
        step.question,
        COURIER,
        "paid",
        "delivery",
        "Reject. The customer paid. The problem is late delivery.",
    )
    sys.stdout.write("\nWhat if we change just the first quote?\n")
    review(step.question, CHARGE, "refunded", "billing")
    sys.stdout.write(
        "\nCI practice. Choose first, then compare versions A and B on the same log.\n"
        "This graph has no quote check. The exercise checks both recordings locally.\n"
        "Both fit the schema. To pass, each needs the expected action and an exact\n"
        "quote from this log. As with support, you decide if the quote is relevant.\n"
        "1 Inspect the test   2 Inspect the runner   3 Get the upstream log\n"
        "Choose 3 for conflicting signals or insufficient evidence.\n"
    )
    for case in cases:
        sys.stdout.write(
            f"\nJob               {case.job!r}\nLog               {case.log!r}\n"
        )
        action = ACTIONS[choose("Next step?", tuple(ACTIONS))]
        sys.stdout.write(
            f"Your choice       {action}\n"
            f"Expected action   {case.expected.action}\n"
            f"Example quote     {case.expected.quote!r}\n"
        )
        baseline = show_answer("A", case.a, case)
        candidate = show_answer("B", case.b, case)
        sys.stdout.write(f"Change            {case_change(baseline, candidate)}\n")
    sys.stdout.write(
        "\nTurn a miss into a test. Open examples/ci-decision/cases.json.\n"
        "Keep the first three cases in place. Copy one to the end of the array.\n"
        "Invent a job and log with the same clues. Leave out private details.\n"
        "Choose the expected action and a sample quote from your log first.\n"
        "Write the mistake as A and a possible fix as B. Repeat the exercise.\n"
        "Different quotes can pass here.\n"
        "For saved runs, kora eval compare checks the entire expected JSON.\n"
        "Find the template in examples/ci-decision/graph.py.\n"
        "Rehearsal complete. Nothing was approved or released.\n"
    )


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        cancel()
    except QuoteUnavailable:
        raise SystemExit("Invalid quote evidence. Cannot ask for a verdict.") from None
    except (OSError, CompileIncomplete):
        raise SystemExit("Cannot read or verify the examples.") from None
