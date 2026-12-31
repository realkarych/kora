from typing import cast

from pydantic import MISSING

from kora.ir.json import JsonObject
from kora.ir.personal_dag import builtin_config
from kora.ir.topology import FanOutNode
from kora.ir.transforms import InvalidTransform


def list_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {"items": {"type": "array"}},
        "required": ["items"],
    }


def list_command(operation: str, inputs: JsonObject, spec: JsonObject) -> JsonObject:
    return {
        "kind": "command",
        "inputs": inputs,
        "config": builtin_config(operation, list(inputs), spec),
        "outputs": {
            "result": {"type": "CommandResult"},
            "output": {
                "type": "StructuredOutput",
                "schema": {"type": "object"}
                if operation == "scatter"
                else list_schema(),
            },
        },
    }


def lower_fan_out(
    name: str, wrapper: FanOutNode, steps: dict[str, JsonObject], export: JsonObject
) -> dict[str, JsonObject]:
    config = wrapper.config
    limit = 64 if config.max_items is MISSING else config.max_items
    parallel = 1 if config.max_parallel is MISSING else config.max_parallel
    skip = config.skip_failures is True
    if len(name) > 54 or wrapper.inputs is MISSING or len(steps) != 1:
        raise InvalidTransform(
            "Use one mapped step and a name of at most 54 characters."
        )
    local, step = next(iter(steps.items()))
    bindings = step.get("inputs")
    if (
        export.get("from") != local
        or "path" in export
        or export.get("type") != "StructuredOutput"
        or not isinstance(bindings, dict)
        or not bindings
        or "attempt_invariant" in step
        or "trigger_rule" in step
    ):
        raise InvalidTransform(
            "Return one complete structured output of the mapped step."
        )
    source = wrapper.inputs[config.over].model_dump(mode="json", by_alias=True)
    source["type"] = "StructuredOutput"
    batch = name + "__batch"
    spec: JsonObject = {
        "wrapper": name,
        "limit": limit,
        "parallel": parallel,
        "skip_failures": skip,
        "key": "id" if config.key is MISSING else config.key,
        "state_key": None if config.state_key is MISSING else config.state_key,
    }
    nodes = {batch: list_command("scatter", {"items": source}, spec)}
    anchor: JsonObject = {"from": batch, "output": "output", "type": "StructuredOutput"}
    collected: JsonObject = {"batch": anchor}
    for index in range(limit):
        field = f"item{index}"
        path = f"{name}__{field}"
        inputs: JsonObject = {}
        for port, ref in bindings.items():
            if not isinstance(ref, dict) or ref.get("from") != "$params":
                raise InvalidTransform(
                    "Bind each mapped input to PARAMS or a field of PARAMS."
                )
            suffix = ref.get("path")
            inputs[port] = {
                **anchor,
                "path": field + ("." + str(suffix) if suffix else ""),
            }
        nodes[path] = {**step, "inputs": inputs}
        collected[field] = {
            "from": path,
            "output": cast(str, export["output"]),
            "type": "StructuredOutput",
            "optional": True,
        }
    nodes[name] = list_command(
        "collect", collected, {"limit": limit, "skip_failures": skip}
    )
    nodes[name]["trigger_rule"] = (
        "one_success" if skip else "none_failed_min_one_success"
    )
    return nodes
