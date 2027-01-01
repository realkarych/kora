from collections.abc import Sequence
from typing import Final, Literal, overload

from pydantic import MISSING, BaseModel

from kora.graph.authoring import (
    CompareSets,
    Input,
    Merge,
    PickWinner,
    Project,
    Schema,
    StructuredOutput,
    VcsRef,
)
from kora.graph.choices import CheckRule, MediaMode
from kora.graph.references import (
    AgentStep,
    CandidateStep,
    Change,
    ChangeCommandStep,
    CheckStep,
    CommandStep,
    GateStep,
    GitStep,
    Port,
    ReportStep,
    Selection,
    SelectorStep,
    StructuredStep,
    SubgraphStep,
    TransformStep,
    static_only,
)
from kora.graph.steps import SubgraphBody
from kora.harness import Claude, Codex, Harness, Pi
from kora.policy import Retry, TriggerRule


class Nodes:
    """Step declarations available under node in a graph or a subgraph body."""

    @staticmethod
    def fan_out(
        node_id: str,
        /,
        *,
        items: Port | Selection,
        body: SubgraphBody,
        max_parallel: int = 1,
        max_items: int = 64,
        skip_failures: bool = False,
        state_key: str | None = None,
        key: str = "id",
        include_indices: bool = False,
        commit_on: Literal["item_success", "run_success"] = "item_success",
    ) -> TransformStep:
        """Map a single-step body over the list. PARAMS inside the body is one item."""
        static_only()

    @staticmethod
    def discover(
        node_id: str, /, *, items: Port | Selection, extensions: list[str]
    ) -> TransformStep:
        """List matching media under the selected directories in the media root."""
        static_only()

    @staticmethod
    def state_filter(
        node_id: str, /, *, items: Port | Selection, state_key: str, key: str = "id"
    ) -> TransformStep:
        """Snapshot unseen items in source order."""
        static_only()

    @staticmethod
    def rank(
        node_id: str,
        /,
        *,
        items: Port | Selection,
        limit: int,
        score: str | None = None,
        flatten: str | None = None,
        dedup_by: str | None = None,
    ) -> TransformStep:
        """Flatten, rank and deduplicate items before taking the first K."""
        static_only()

    @staticmethod
    def step(
        node_id: str,
        /,
        *,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        sha256: str,
        effect: Literal["read_only", "idempotent_write", "non_idempotent_write"],
        secrets: list[str] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
    ) -> TransformStep:
        """Run a pinned Personal module with only its provisioned secret aliases."""
        static_only()

    @staticmethod
    def wait(
        node_id: str,
        /,
        *,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        event: str,
        timeout_seconds: int,
    ) -> TransformStep:
        """Wait durably for a named operator event and expose its payload on .output."""
        static_only()

    @staticmethod
    def evaluate(
        node_id: str,
        /,
        *,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        sha256: str,
    ) -> TransformStep:
        """Run a pinned read-only evaluator over named inputs."""
        static_only()

    @staticmethod
    def publish(
        node_id: str,
        /,
        *,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        destination: str,
        mode: Literal["dry_run", "live"] = "dry_run",
        dedup_key: str | None = None,
        on_existing: Literal["reuse", "skip", "fail"] = "reuse",
        labels: list[str] | None = None,
        notify_inbox: bool = False,
        notify_mentions: list[str] | None = None,
    ) -> TransformStep:
        """Preview publication or deliver to a configured Personal destination."""
        static_only()

    @overload
    @staticmethod
    def agent(
        node_id: str,
        /,
        *,
        harness: Harness | Claude | Codex | Pi,
        prompt: str,
        inputs: list[Input] | MISSING = MISSING,
        output_schema: type[BaseModel] | Schema,
        outputs: Sequence[StructuredOutput[Literal["summary"]] | VcsRef]
        | MISSING = MISSING,
        workspace: Change | MISSING = MISSING,
        repo: str | MISSING = MISSING,
        rev: str | MISSING = MISSING,
        images: list[str] | MISSING = MISSING,
        media: list[str] | MISSING = MISSING,
        media_mode: MediaMode | MISSING = MISSING,
        media_provider: str | MISSING = MISSING,
        required_mcp: list[str] | MISSING = MISSING,
        skills: list[str] | MISSING = MISSING,
        mcp: bool | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> AgentStep:
        """Run an agent in a private workspace and read its answer on .summary."""

    @overload
    @staticmethod
    def agent(
        node_id: str,
        /,
        *,
        harness: Harness | Claude | Codex | Pi,
        prompt: str,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        outputs: list[StructuredOutput[str]],
        workspace: Change | MISSING = MISSING,
        repo: str | MISSING = MISSING,
        rev: str | MISSING = MISSING,
        images: list[str] | MISSING = MISSING,
        media: list[str] | MISSING = MISSING,
        media_mode: MediaMode | MISSING = MISSING,
        media_provider: str | MISSING = MISSING,
        required_mcp: list[str] | MISSING = MISSING,
        skills: list[str] | MISSING = MISSING,
        mcp: bool | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> StructuredStep:
        """Read a custom output through .port, using the declared name in the graph."""

    @overload
    @staticmethod
    def agent(
        node_id: str,
        /,
        *,
        harness: Harness,
        prompt: str,
        outputs: list[StructuredOutput[Literal["summary"]]],
    ) -> AgentStep:
        """Produce a summary for a Git approval graph without a candidate change."""

    @overload
    @staticmethod
    def agent(
        node_id: str,
        /,
        *,
        harness: Literal[Harness.CLAUDE],
        prompt: str,
        outputs: list[VcsRef],
        trust_repo_config: Literal[False],
        inputs: list[Input] | MISSING = MISSING,
    ) -> GitStep:
        """Produce a Git change for a command and approval with repository trust off."""

    @overload
    @staticmethod
    def agent(
        node_id: str,
        /,
        *,
        harness: Literal[Harness.CLAUDE],
        prompt: str,
        outputs: list[VcsRef | StructuredOutput[Literal["summary"]]],
        trust_repo_config: Literal[False],
        output_schema: type[BaseModel] | Schema,
        inputs: list[Input] | MISSING = MISSING,
    ) -> CandidateStep:
        """Produce a Git change and a structured summary for candidate selection."""

    @staticmethod
    def agent(
        node_id: str,
        /,
        *,
        harness: Harness | Claude | Codex | Pi,
        prompt: str,
        inputs: list[Input] | MISSING = MISSING,
        output_schema: type[BaseModel] | Schema | MISSING = MISSING,
        outputs: Sequence[StructuredOutput[str] | VcsRef] | MISSING = MISSING,
        workspace: Change | MISSING = MISSING,
        repo: str | MISSING = MISSING,
        rev: str | MISSING = MISSING,
        images: list[str] | MISSING = MISSING,
        media: list[str] | MISSING = MISSING,
        media_mode: MediaMode | MISSING = MISSING,
        media_provider: str | MISSING = MISSING,
        required_mcp: list[str] | MISSING = MISSING,
        skills: list[str] | MISSING = MISSING,
        mcp: bool | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
        trust_repo_config: Literal[False] | MISSING = MISSING,
    ) -> StructuredStep | GitStep:
        """Ask an agent to produce a structured answer.

        Personal agents can run commands and access the network. By default
        they work in an empty private directory. Supply a registered repo and
        its full commit ID as rev for a new Git worktree and a local patch.
        Omit trust_repo_config for these steps. Only agents with a VcsRef
        output require trust_repo_config=False.
        Images and SKILL.md paths are relative to that commit. Set mcp=True
        only if the operator authorized native MCP for the repository.

        For one scratch video choose MediaMode.FRAMES to supply sampled
        images or MediaMode.NATIVE with media_provider and mcp=True to
        authorize the named provider to receive the original video.

        Bind run data with inputs=[Input("data", PARAMS)]. Pass a BaseModel
        class or Schema as output_schema. The default output is .summary.
        Set retry=Retry(max_attempts=2) to allow one retry on a personal service.
        In a subgraph, attempt_invariant=True reuses the first iteration's answer.
        """
        static_only()

    @overload
    @staticmethod
    def transform(
        node_id: str,
        /,
        *,
        op: Project | Merge | CompareSets | PickWinner,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        outputs: list[StructuredOutput[Literal["output"]]] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> TransformStep:
        """Run a built-in operation and read the validated result on .output."""

    @overload
    @staticmethod
    def transform(
        node_id: str,
        /,
        *,
        op: Project | Merge | CompareSets | PickWinner,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        outputs: list[StructuredOutput[str]],
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> StructuredStep:
        """Read a custom output through .port, using the declared name in the graph."""

    @staticmethod
    def transform(
        node_id: str,
        /,
        *,
        op: Project | Merge | CompareSets | PickWinner,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        outputs: Sequence[StructuredOutput[str]] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> StructuredStep:
        """Run Project, Merge, CompareSets or PickWinner on named inputs.

        Read the checked result on .output by default. To copy a field use
        op=Project([Copy("title", "draft.title")]) with an input named draft.
        Set trigger_rule for a branch join and retry for eligible failures.
        """
        static_only()

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        op: Project | Merge | CompareSets | PickWinner,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        outputs: list[StructuredOutput[Literal["output"]]] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> TransformStep:
        """Run a built-in operation with the same options as node.transform."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        op: Project | Merge | CompareSets | PickWinner,
        inputs: list[Input],
        output_schema: type[BaseModel] | Schema,
        outputs: list[StructuredOutput[str]],
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> StructuredStep:
        """Read a custom output through .port, using the declared name in the graph."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str],
    ) -> GateStep:
        """Run a Git check after a summary-only agent with check.after(prepare)."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str],
        workspace: Change,
        inputs: list[Input],
    ) -> ChangeCommandStep:
        """Check the change bound to both workspace and the change input."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str],
        inputs: list[Input],
        outputs: list[StructuredOutput[Literal["report"]]],
        output_file: str,
        workspace: Change | MISSING = MISSING,
    ) -> ReportStep:
        """Read .report from an installed feedback command or a Git benchmark."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str],
        inputs: list[Input],
        outputs: list[StructuredOutput[Literal["winner"]]],
        output_file: str,
    ) -> SelectorStep:
        """Select .winner from the candidate changes, reports and benchmark gates."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str] | str | MISSING = MISSING,
        profile: str | MISSING = MISSING,
        workspace: Change | tuple[str, str],
        inputs: list[Input] | MISSING = MISSING,
        timeout_seconds: int | MISSING = MISSING,
        output_file: str | MISSING = MISSING,
        output_schema: type[BaseModel] | Schema | MISSING = MISSING,
        outputs: list[StructuredOutput[Literal["report"]]] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
    ) -> ReportStep:
        """Run a trusted profile or an enabled Personal literal command."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str] | str | MISSING = MISSING,
        profile: str | MISSING = MISSING,
        repo: str,
        rev: str,
        inputs: list[Input] | MISSING = MISSING,
        timeout_seconds: int | MISSING = MISSING,
        output_file: str | MISSING = MISSING,
        output_schema: type[BaseModel] | Schema | MISSING = MISSING,
        outputs: list[StructuredOutput[Literal["report"]]] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
    ) -> ReportStep:
        """Run a trusted profile or an enabled Personal literal command."""

    @overload
    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str] | str | MISSING = MISSING,
        profile: str | MISSING = MISSING,
        inputs: list[Input],
        timeout_seconds: int | MISSING = MISSING,
        output_file: str | MISSING = MISSING,
        output_schema: type[BaseModel] | Schema | MISSING = MISSING,
        outputs: list[StructuredOutput[Literal["report"]]] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
    ) -> ReportStep:
        """Run a trusted profile or an enabled Personal literal command."""

    @staticmethod
    def command(
        node_id: str,
        /,
        *,
        cmd: list[str] | str | MISSING = MISSING,
        profile: str | MISSING = MISSING,
        repo: str | MISSING = MISSING,
        rev: str | MISSING = MISSING,
        timeout_seconds: int | MISSING = MISSING,
        op: Project | Merge | CompareSets | PickWinner | MISSING = MISSING,
        inputs: list[Input] | MISSING = MISSING,
        output_schema: type[BaseModel] | Schema | MISSING = MISSING,
        outputs: Sequence[StructuredOutput[str]] | MISSING = MISSING,
        output_file: str | MISSING = MISSING,
        workspace: Change | tuple[str, str] | MISSING = MISSING,
        retry: Retry | MISSING = MISSING,
        trigger_rule: TriggerRule | MISSING = MISSING,
        attempt_invariant: Literal[True] | MISSING = MISSING,
    ) -> StructuredStep | CommandStep:
        """Choose a built-in operation with op or a supported command with cmd.

        Use a profile on a registered workspace or bind a change with Input.
        Personal repositories can also opt in to static argv lists.
        Read verification evidence from the report port.
        """
        static_only()

    @staticmethod
    def check(
        node_id: Literal["quote_source"],
        /,
        *,
        rule: CheckRule,
        inputs: list[Input],
        source: Literal["data.message"],
        quote: Literal["answer.quote"],
    ) -> CheckStep:
        """Check an exact quote against its source in the recorded support review.

        Bind data to PARAMS and answer to the classifier's summary. Pass
        the check's .report as evidence to node.human_input.
        """
        static_only()

    @staticmethod
    def human_input(
        node_id: str,
        /,
        *,
        result: AgentStep,
        question: str,
        evidence: Port | MISSING = MISSING,
    ) -> None:
        """End a team graph with an Inbox question about the agent's result.

        Pass the agent variable itself as result. Keep its default .summary
        output for Inbox review. The recorded quote review
        additionally requires evidence from node.check. The wait expires in one hour.
        """
        static_only()

    @staticmethod
    def subgraph(
        node_id: str, /, *, body: SubgraphBody, max_attempts: Literal[1, 2, 3]
    ) -> SubgraphStep:
        """Run a declared @subgraph body for up to three iterations.

        Pass the body function by name. Read the named Export after success.
        max_attempts includes the first iteration and is separate from step retries.
        """
        static_only()


node: Final[Nodes] = Nodes()
