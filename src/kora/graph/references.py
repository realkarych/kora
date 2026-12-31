from typing import Never

from kora.ir.errors import GraphError


class StaticDeclarationError(GraphError, RuntimeError):
    """Raised when Python executes a static graph declaration."""


def static_only() -> Never:
    """Reject execution of a graph declaration outside the static compiler."""
    raise StaticDeclarationError(
        "Graph declarations are static. Use kora compile graph.py --format json."
    )


class Port:
    """A structured output reference, such as classify.summary.

    Pass it to Input, select or optional. The value becomes available when
    the producer succeeds. Graph definitions cannot read it as Python data.
    """


class Change:
    """The Git commit produced by an agent. Use it as a workspace or a change input."""


class Selection:
    """A field reference returned by select(source, path)."""


class PortSelection(Selection):
    """A selected producer field. Wrap it in optional for a skipped branch."""


class OptionalInput:
    """A reference returned by optional for a join after a branch."""


class Step:
    """A graph step. Use the variable itself as a branch target.

    Pass its structured output to Input to order dependent steps. A branch
    can be a target of another branch but does not supply any data.
    """


class StructuredStep(Step):
    """A personal step with one structured output, optionally named by the author."""

    @property
    def port(self) -> Port:
        """Reference the declared output even when it has a custom name.

        For outputs=[StructuredOutput("matches")] use search.port. The
        compiled graph records the output as matches.
        """
        static_only()


class AgentStep(StructuredStep):
    """An agent that produces a validated JSON answer."""

    @property
    def change(self) -> Change:
        """Use the explicitly declared change as an isolated workspace."""
        static_only()

    @property
    def summary(self) -> Port:
        """Read the default agent answer validated against output_schema."""
        static_only()


class GitStep(Step):
    """A Git agent whose candidate commit can be verified and approved."""

    @property
    def change(self) -> Change:
        """Bind the candidate commit to a command workspace, gate or approval."""
        static_only()


class CandidateStep(GitStep):
    """A Git candidate with a structured answer in addition to its change."""

    @property
    def summary(self) -> Port:
        """Read the candidate's answer validated against output_schema."""
        static_only()


class TransformStep(StructuredStep):
    """The result of a Project, Merge, CompareSets or PickWinner operation."""

    @property
    def output(self) -> Port:
        """Read the default structured result of the built-in operation."""
        static_only()


class CommandStep(Step):
    """A command whose complete result can be bound to a Git approval or selector."""


class GateStep(CommandStep):
    """A command verifying the preceding agent in a CLI approval graph."""

    def after(self, producer: AgentStep | GitStep, /) -> None:
        """Order this gate after its agent, for example check.after(prepare)."""
        static_only()


class ReportStep(CommandStep):
    """The installed feedback report or a candidate benchmark command."""

    @property
    def report(self) -> Port:
        """Read the structured report written by the command."""
        static_only()


class ChangeCommandStep(GateStep, ReportStep):
    """A change check usable as a gate or a trusted verification report."""

    @property
    def result(self) -> Port:
        """Bind the trusted command verification report to a publisher."""
        static_only()


class SelectorStep(CommandStep):
    """The selector command that chooses between benchmarked Git candidates."""

    @property
    def winner(self) -> Port:
        """Bind the selected change to the winner input of a VCS approval."""
        static_only()


class CheckStep(Step):
    """Evidence from the recorded support review's quote check."""

    @property
    def report(self) -> Port:
        """Pass this report to node.human_input as evidence."""
        static_only()


class SubgraphStep(StructuredStep):
    """A subgraph call with a single named Export."""

    @property
    def result(self) -> Port:
        """Read the successful iteration's output for Export("result", port)."""
        static_only()
