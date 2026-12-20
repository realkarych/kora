from collections.abc import Iterator, Mapping

from pydantic import MISSING

from kora.cel.diagnostics import DiagnosticError
from kora.cel.paths import Field, parse_path
from kora.ir.declarations import InputRef
from kora.ir.topology import CommandNode, HumanInputNode, Node

MAX_BOUND_GATE_DIGESTS: int = 32
Path = tuple[str | int, ...]


def _exact_input_name(expression: str) -> str | None:
    try:
        steps = parse_path(expression).steps
    except DiagnosticError:
        return None
    if len(steps) == 2 and steps[0] == Field("inputs") and isinstance(steps[1], Field):
        return steps[1].name
    return None


def _is_direct_command_result(reference: InputRef, nodes: Mapping[str, Node]) -> bool:
    return (
        reference.type == "CommandResult"
        and reference.from_ is not MISSING
        and isinstance(nodes.get(reference.from_), CommandNode)
        and reference.output == "result"
        and reference.path is MISSING
        and reference.optional is not True
    )


def _context_is_supported(context: str, inputs: Mapping[str, InputRef]) -> bool:
    try:
        steps = parse_path(context).steps
    except DiagnosticError:
        return True
    names_declared_input = (
        len(steps) >= 2
        and steps[0] == Field("inputs")
        and isinstance(steps[1], Field)
        and steps[1].name in inputs
    )
    return not names_declared_input or len(steps) == 2


def cli_approval_installation_findings(
    node: HumanInputNode,
    nodes: Mapping[str, Node],
    *,
    reads_heads: bool = False,
) -> Iterator[tuple[Path, str]]:
    """Yield installation findings for a CLI human_input approval node."""
    inputs = {} if node.inputs is MISSING else node.inputs
    config = node.config
    if config.context is not MISSING and not _context_is_supported(
        config.context, inputs
    ):
        yield (("config", "context"), "CLI approval requires its exact input context.")
    if config.channel != "cli":
        yield (
            ("config", "channel"),
            "Only CLI approval is available in this installation.",
        )
    if config.binds is MISSING:
        if len(inputs) != 1:
            yield ("inputs",), "CLI approval requires exactly one input."
        else:
            name, reference = next(iter(inputs.items()))
            if not _is_direct_command_result(reference, nodes):
                yield ("inputs", name), "CLI approval requires a direct command result."
        return
    if not reads_heads:
        if len(inputs) != 1:
            yield ("inputs",), "CLI approval requires exactly one input."
        else:
            name, reference = next(iter(inputs.items()))
            if not _is_direct_command_result(reference, nodes):
                yield ("inputs", name), "CLI approval requires a direct command result."
        yield ("config", "binds"), "Bound approval is unavailable in this installation."
        return
    binds = config.binds
    vcs_input_name = (
        None if binds.vcs_ref is MISSING else _exact_input_name(binds.vcs_ref)
    )
    vcs_input = None if vcs_input_name is None else inputs.get(vcs_input_name)
    if (
        vcs_input_name is None
        or vcs_input is None
        or vcs_input.type != "VcsRef"
        or vcs_input.optional is True
    ):
        yield (
            ("config", "binds", "vcs_ref"),
            "Bound approval requires a declared non-optional VcsRef input.",
        )
    gate_names: set[str] = set()
    if binds.gate_digests is not MISSING:
        if not binds.gate_digests or len(binds.gate_digests) > MAX_BOUND_GATE_DIGESTS:
            yield (
                ("config", "binds", "gate_digests"),
                "Bound approval requires 1 to 32 gate_digests inputs.",
            )
        else:
            for index, expression in enumerate(binds.gate_digests):
                gate_name = _exact_input_name(expression)
                gate_ref = None if gate_name is None else inputs.get(gate_name)
                if (
                    gate_name is None
                    or gate_ref is None
                    or not _is_direct_command_result(gate_ref, nodes)
                ):
                    yield (
                        ("config", "binds", "gate_digests", index),
                        "Bound approval gate digest must reference a direct command "
                        "result.",
                    )
                elif gate_name in gate_names:
                    yield (
                        ("config", "binds", "gate_digests", index),
                        "Bound approval gate_digests entries must be unique.",
                    )
                else:
                    gate_names.add(gate_name)
    for name, reference in inputs.items():
        if name == vcs_input_name:
            continue
        if not _is_direct_command_result(reference, nodes):
            yield (
                ("inputs", name),
                "Bound approval non-VcsRef inputs must be direct command results.",
            )
        elif binds.gate_digests is not MISSING and name not in gate_names:
            yield (
                ("inputs", name),
                "Bound approval command input must be listed in gate_digests.",
            )
