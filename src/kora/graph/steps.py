from collections.abc import Callable
from typing import Literal, TypeAlias, overload

from pydantic import MISSING, BaseModel

from kora.graph.authoring import (
    ApprovalBindings,
    BranchTargets,
    Case,
    Export,
    Input,
    Review,
    Rotation,
    Schema,
)
from kora.graph.choices import ApprovalChannel, OnExpiry, RunParameters, Runtime, Vcs
from kora.graph.references import (
    OptionalInput,
    Port,
    PortSelection,
    Selection,
    Step,
    static_only,
)

GraphBody: TypeAlias = Callable[[], None]
SubgraphBody: TypeAlias = Callable[[], Export]


@overload
def graph(
    *,
    namespace: str,
    runtime: Runtime,
    params: type[BaseModel] | Schema | MISSING = MISSING,
    review: Review | MISSING = MISSING,
    rotation: Rotation | MISSING = MISSING,
) -> Callable[[GraphBody], GraphBody]:
    """Declare a local workflow. Omitting params accepts any input object."""


@overload
def graph(
    *,
    namespace: str,
    runtime: Runtime,
    repo: str,
    rev: str,
    vcs: Vcs,
    params: type[BaseModel] | Schema | MISSING = MISSING,
) -> Callable[[GraphBody], GraphBody]:
    """Declare a Git workflow. Supply params only for candidate selection."""


def graph(
    *,
    namespace: str,
    runtime: Runtime,
    params: type[BaseModel] | Schema | MISSING = MISSING,
    review: Review | MISSING = MISSING,
    rotation: Rotation | MISSING = MISSING,
    repo: str | MISSING = MISSING,
    rev: str | MISSING = MISSING,
    vcs: Vcs | MISSING = MISSING,
) -> Callable[[GraphBody], GraphBody]:
    """Declare the one parameterless workflow function in graph.py.

    The function name identifies the graph in namespace. Use runtime=Runtime.LOCAL
    and pass a BaseModel class or Schema as params to validate run inputs.
    Omit params for an open personal input object. Git approval graphs need
    repo, rev and vcs=Vcs.GIT and default to an empty closed input object.
    Run kora compile graph.py --format json to check the file without executing it.
    """
    static_only()


def subgraph(body: SubgraphBody, /) -> SubgraphBody:
    """Declare a draft-and-check body above the main graph.

    Apply @subgraph without parentheses. Call the body once via node.subgraph,
    route the failed branch to FAIL_ATTEMPT and return one Export.
    """
    static_only()


@overload
def select(source: RunParameters, path: str, /) -> Selection:
    """Read a required field of PARAMS, e.g. select(PARAMS, "message")."""


@overload
def select(source: Port, path: str, /) -> PortSelection:
    """Read a producer field. Use optional(select(step.summary, "text")) at a join."""


def select(source: RunParameters | Port, path: str, /) -> Selection:
    """Read a dotted object path from run parameters or a structured output.

    Input("items", select(find.summary, "matches.ids")) binds only the IDs.
    A missing field fails the consuming step.
    """
    static_only()


def optional(source: Port | PortSelection, /) -> OptionalInput:
    """Allow a skipped branch to omit its input on a join.

    Wrap a port or select(port, path) and set the join's trigger_rule to
    TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS or TriggerRule.ONE_SUCCESS.
    Only producer outputs can be optional. Failed producers still block the join.
    """
    static_only()


@overload
def branch(
    node_id: str,
    /,
    *,
    inputs: list[Input],
    when: str,
    then: BranchTargets,
    otherwise: BranchTargets,
) -> Step:
    """Route to then if the CEL condition is true, or to otherwise."""


@overload
def branch(
    node_id: str,
    /,
    *,
    inputs: list[Input],
    cases: list[Case],
    default: BranchTargets,
) -> Step:
    """Test each Case in order and fall back to default if none match."""


def branch(
    node_id: str,
    /,
    *,
    inputs: list[Input],
    when: str | MISSING = MISSING,
    then: BranchTargets | MISSING = MISSING,
    otherwise: BranchTargets | MISSING = MISSING,
    cases: list[Case] | MISSING = MISSING,
    default: BranchTargets | MISSING = MISSING,
) -> Step:
    """Route required producer outputs using checked CEL expressions.

    Supply when, then and otherwise for two paths, or a list of Case objects
    and a default for ordered choices. Each target can be a step or a group of steps.
    In a subgraph, use FAIL_ATTEMPT on one side to request another iteration.
    """
    static_only()


@overload
def approval(
    node_id: str,
    /,
    *,
    channel: Literal[ApprovalChannel.CLI],
    timeout: str,
    on_expiry: OnExpiry,
    inputs: list[Input],
    binds: ApprovalBindings | MISSING = MISSING,
) -> None:
    """Ask for CLI approval of a gate. Bind the change too if the agent produced one."""


@overload
def approval(
    node_id: str,
    /,
    *,
    channel: Literal[ApprovalChannel.VCS],
    timeout: str,
    on_expiry: OnExpiry,
    inputs: list[Input],
    binds: ApprovalBindings,
    draft: Literal[True],
) -> None:
    """Request draft VCS approval for the winner and all candidate checks."""


def approval(
    node_id: str,
    /,
    *,
    channel: ApprovalChannel,
    timeout: str,
    on_expiry: OnExpiry,
    inputs: list[Input],
    binds: ApprovalBindings | MISSING = MISSING,
    draft: Literal[True] | MISSING = MISSING,
) -> None:
    """Request approval after the command gates in a Git graph.

    Pass the command itself as Input("gate", check). Use ApprovalBindings to
    name the exact change and gate digests. Candidate selection requires
    channel=ApprovalChannel.VCS and draft=True. A timeout fails the step.
    """
    static_only()
