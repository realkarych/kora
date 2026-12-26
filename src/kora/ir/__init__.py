from typing import TYPE_CHECKING

from kora.ir.diagnostics import (
    ConfigWarning,
    ContractViolation,
    Diagnostic,
    SourceLocation,
)

if TYPE_CHECKING:
    from kora.ir.agent_session import (
        AgentSession,
        AgentSessionValidationError,
        agent_session_digest,
        canonical_agent_session,
        parse_agent_session,
        parse_agent_session_json,
        require_agent_session_revision,
        summarize_agent_session,
        verify_agent_session_transcript,
    )
    from kora.ir.approval_defaults import (
        ApprovalDefaultResult,
        validate_approval_defaults,
    )
    from kora.ir.approval_predicates import (
        ApprovalResponsePredicateResult,
        validate_approval_response_predicates,
    )
    from kora.ir.branch_expressions import (
        BranchExpressionResult,
        validate_branch_expressions,
    )
    from kora.ir.command_result import (
        CommandResult,
        CommandResultValidationError,
        canonical_command_result,
        command_result_digest,
        parse_command_result,
        parse_command_result_json,
        require_command_result_revision,
        summarize_command_result,
        verify_command_result_captures,
    )
    from kora.ir.config import (
        AgentConfig,
        BranchCase,
        BranchConfig,
        CodingOptions,
        CommandConfig,
        CommandResource,
        EventSelector,
        FanOutConfig,
        HumanInputBinds,
        HumanInputConfig,
        McpServer,
        NetworkPolicy,
        NodeLimits,
        Retry,
        SensorPoll,
        SubagentConfig,
        SubgraphNodeConfig,
        TimerConfig,
        WaitEventConfig,
        Workspace,
    )
    from kora.ir.contracts import (
        BuiltinTypeContract,
        CustomTypeContract,
        TypeBehavior,
        TypeContract,
    )
    from kora.ir.data import IrJsonObjectField, IrJsonValueField
    from kora.ir.declarations import (
        InputRef,
        IrSourceLocation,
        OutputDecl,
        OutputTarget,
        ParameterTarget,
        SubgraphOutput,
        TargetConfig,
    )
    from kora.ir.diagnostic_collection import (
        DiagnosticCollection,
        DiagnosticCollectionError,
        DiagnosticCollector,
    )
    from kora.ir.document import GraphDocument, Provenance, inspect_ir_root
    from kora.ir.edge_types import EdgeTypeResult, validate_edge_types
    from kora.ir.export import export_ir, render_ir_json
    from kora.ir.export_types import ExportTypeResult, validate_export_types
    from kora.ir.expression_syntax import (
        ExpressionSyntaxResult,
        validate_expression_syntax,
    )
    from kora.ir.fan_out_types import FanOutTypeResult, validate_fan_out_types
    from kora.ir.first_slice_configuration import (
        FirstSliceConfigurationResult,
        validate_first_slice_configuration,
    )
    from kora.ir.graph_links import GraphLinkResult, validate_graph_links
    from kora.ir.inline_schemas import InlineSchemaResult, validate_inline_schemas
    from kora.ir.input_paths import InputPathResult, validate_input_paths
    from kora.ir.node import ErrorClass, ToolPolicy
    from kora.ir.output_schemas import OutputSchemaResult, validate_output_schemas
    from kora.ir.previous_attempt import PreviousAttempt, PreviousAttemptValidationError
    from kora.ir.retry_expressions import (
        RetryExpressionResult,
        validate_retry_expressions,
    )
    from kora.ir.root_previous_attempts import (
        RootPreviousAttemptResult,
        validate_root_previous_attempt_refs,
    )
    from kora.ir.runtime import (
        Concurrency,
        ProviderRetry,
        Retention,
        RuntimeSection,
        SecretsSection,
    )
    from kora.ir.secret_aliases import SecretAliasResult, validate_secret_aliases
    from kora.ir.structured_output import (
        StructuredOutput,
        StructuredOutputValidationError,
        canonical_structured_output,
        parse_structured_output,
        parse_structured_output_json,
        require_structured_output_revision,
        structured_output_digest,
        summarize_structured_output,
    )
    from kora.ir.structured_schema_input import (
        PreparedStructuredSchemaInput,
        StructuredSchemaPreparationAccounting,
        StructuredSchemaPreparationInput,
        StructuredSchemaPreparationRefusal,
    )
    from kora.ir.structured_schema_preparation import prepare_structured_schema_input
    from kora.ir.subgraph_interfaces import (
        SubgraphInterfaceResult,
        validate_subgraph_interfaces,
    )
    from kora.ir.target_parameter_types import (
        KnownTargetParameterTypeResult,
        validate_known_target_parameter_types,
    )
    from kora.ir.tool_policies import ToolPolicyResult, validate_tool_policies
    from kora.ir.topology import (
        AgentNode,
        BranchNode,
        CommandNode,
        FanOutNode,
        Graph,
        GraphBody,
        HumanInputNode,
        Node,
        Subgraph,
        SubgraphNode,
        TimerNode,
        WaitEventNode,
    )
    from kora.ir.trigger import (
        CronTrigger,
        GraphTrigger,
        ManualTrigger,
        SensorTrigger,
        Trigger,
        WebhookAuth,
        WebhookTrigger,
    )
    from kora.ir.trigger_expressions import (
        SensorTriggerExpressionResult,
        validate_sensor_trigger_expressions,
    )
    from kora.ir.type_declarations import (
        TypeDeclarationResult,
        validate_type_declarations,
    )
    from kora.ir.type_schemas import TypeSchemaResult, validate_type_schemas
    from kora.ir.vcs_ref import PrincipalRef, VcsRef
    from kora.ir.wait_expressions import (
        WaitExpressionResult,
        validate_wait_expressions,
    )

__all__ = [
    "RetryExpressionResult",
    "validate_retry_expressions",
    "WaitExpressionResult",
    "validate_wait_expressions",
    "BranchExpressionResult",
    "validate_branch_expressions",
    "SensorTriggerExpressionResult",
    "validate_sensor_trigger_expressions",
    "KnownTargetParameterTypeResult",
    "validate_known_target_parameter_types",
    "RootPreviousAttemptResult",
    "validate_root_previous_attempt_refs",
    "FirstSliceConfigurationResult",
    "validate_first_slice_configuration",
    "ApprovalDefaultResult",
    "validate_approval_defaults",
    "ApprovalResponsePredicateResult",
    "validate_approval_response_predicates",
    "SecretAliasResult",
    "validate_secret_aliases",
    "StructuredSchemaPreparationInput",
    "StructuredSchemaPreparationAccounting",
    "StructuredSchemaPreparationRefusal",
    "PreparedStructuredSchemaInput",
    "prepare_structured_schema_input",
    "SubgraphInterfaceResult",
    "validate_subgraph_interfaces",
    "FanOutTypeResult",
    "validate_fan_out_types",
    "ExportTypeResult",
    "validate_export_types",
    "InputPathResult",
    "validate_input_paths",
    "ExpressionSyntaxResult",
    "validate_expression_syntax",
    "EdgeTypeResult",
    "validate_edge_types",
    "OutputSchemaResult",
    "validate_output_schemas",
    "InlineSchemaResult",
    "validate_inline_schemas",
    "TypeSchemaResult",
    "validate_type_schemas",
    "TypeDeclarationResult",
    "validate_type_declarations",
    "DiagnosticCollection",
    "DiagnosticCollectionError",
    "DiagnosticCollector",
    "GraphLinkResult",
    "validate_graph_links",
    "AgentSession",
    "AgentSessionValidationError",
    "canonical_agent_session",
    "agent_session_digest",
    "parse_agent_session",
    "parse_agent_session_json",
    "require_agent_session_revision",
    "summarize_agent_session",
    "verify_agent_session_transcript",
    "CommandResult",
    "CommandResultValidationError",
    "canonical_command_result",
    "command_result_digest",
    "parse_command_result",
    "parse_command_result_json",
    "require_command_result_revision",
    "summarize_command_result",
    "verify_command_result_captures",
    "PreviousAttempt",
    "PreviousAttemptValidationError",
    "StructuredOutput",
    "StructuredOutputValidationError",
    "canonical_structured_output",
    "parse_structured_output",
    "parse_structured_output_json",
    "require_structured_output_revision",
    "structured_output_digest",
    "summarize_structured_output",
    "PrincipalRef",
    "VcsRef",
    "GraphDocument",
    "Provenance",
    "inspect_ir_root",
    "AgentNode",
    "CommandNode",
    "HumanInputNode",
    "WaitEventNode",
    "TimerNode",
    "BranchNode",
    "FanOutNode",
    "SubgraphNode",
    "Node",
    "GraphBody",
    "Subgraph",
    "Graph",
    "BuiltinTypeContract",
    "CustomTypeContract",
    "TypeBehavior",
    "TypeContract",
    "InputRef",
    "IrSourceLocation",
    "OutputDecl",
    "OutputTarget",
    "ParameterTarget",
    "SubgraphOutput",
    "TargetConfig",
    "Concurrency",
    "ProviderRetry",
    "Retention",
    "RuntimeSection",
    "SecretsSection",
    "CronTrigger",
    "GraphTrigger",
    "ManualTrigger",
    "SensorTrigger",
    "Trigger",
    "WebhookAuth",
    "WebhookTrigger",
    "IrJsonObjectField",
    "IrJsonValueField",
    "AgentConfig",
    "SubagentConfig",
    "HumanInputBinds",
    "HumanInputConfig",
    "EventSelector",
    "SensorPoll",
    "WaitEventConfig",
    "TimerConfig",
    "export_ir",
    "render_ir_json",
    "BranchCase",
    "BranchConfig",
    "CodingOptions",
    "CommandConfig",
    "CommandResource",
    "ConfigWarning",
    "ContractViolation",
    "Diagnostic",
    "ErrorClass",
    "FanOutConfig",
    "McpServer",
    "NetworkPolicy",
    "NodeLimits",
    "Retry",
    "SourceLocation",
    "SubgraphNodeConfig",
    "ToolPolicy",
    "ToolPolicyResult",
    "validate_tool_policies",
    "Workspace",
]


def __getattr__(name: str) -> object:
    if name in {"RetryExpressionResult", "validate_retry_expressions"}:
        from kora.ir import retry_expressions

        return getattr(retry_expressions, name)
    if name in {"WaitExpressionResult", "validate_wait_expressions"}:
        from kora.ir import wait_expressions

        return getattr(wait_expressions, name)
    if name in {"BranchExpressionResult", "validate_branch_expressions"}:
        from kora.ir import branch_expressions

        return getattr(branch_expressions, name)
    if name in {"SensorTriggerExpressionResult", "validate_sensor_trigger_expressions"}:
        from kora.ir import trigger_expressions

        return getattr(trigger_expressions, name)
    if name in {
        "KnownTargetParameterTypeResult",
        "validate_known_target_parameter_types",
    }:
        from kora.ir import target_parameter_types

        return getattr(target_parameter_types, name)
    if name in {"RootPreviousAttemptResult", "validate_root_previous_attempt_refs"}:
        from kora.ir import root_previous_attempts

        return getattr(root_previous_attempts, name)
    if name in {"FirstSliceConfigurationResult", "validate_first_slice_configuration"}:
        from kora.ir import first_slice_configuration

        return getattr(first_slice_configuration, name)
    if name in {"ApprovalDefaultResult", "validate_approval_defaults"}:
        from kora.ir import approval_defaults

        return getattr(approval_defaults, name)
    if name in {
        "ApprovalResponsePredicateResult",
        "validate_approval_response_predicates",
    }:
        from kora.ir import approval_predicates

        return getattr(approval_predicates, name)
    if name in {"SecretAliasResult", "validate_secret_aliases"}:
        from kora.ir import secret_aliases

        return getattr(secret_aliases, name)
    if name in {
        "StructuredSchemaPreparationInput",
        "StructuredSchemaPreparationAccounting",
        "StructuredSchemaPreparationRefusal",
        "PreparedStructuredSchemaInput",
    }:
        from kora.ir import structured_schema_input

        return getattr(structured_schema_input, name)
    if name == "prepare_structured_schema_input":
        from kora.ir import structured_schema_preparation

        return structured_schema_preparation.prepare_structured_schema_input
    if name in {"SubgraphInterfaceResult", "validate_subgraph_interfaces"}:
        from kora.ir import subgraph_interfaces

        return getattr(subgraph_interfaces, name)
    if name in {"FanOutTypeResult", "validate_fan_out_types"}:
        from kora.ir import fan_out_types

        return getattr(fan_out_types, name)
    if name in {"ExportTypeResult", "validate_export_types"}:
        from kora.ir import export_types

        return getattr(export_types, name)
    if name in {"InputPathResult", "validate_input_paths"}:
        from kora.ir import input_paths

        return getattr(input_paths, name)
    if name in {"ExpressionSyntaxResult", "validate_expression_syntax"}:
        from kora.ir import expression_syntax

        return getattr(expression_syntax, name)
    if name in {"EdgeTypeResult", "validate_edge_types"}:
        from kora.ir import edge_types

        return getattr(edge_types, name)
    if name in {"OutputSchemaResult", "validate_output_schemas"}:
        from kora.ir import output_schemas

        return getattr(output_schemas, name)
    if name in {"InlineSchemaResult", "validate_inline_schemas"}:
        from kora.ir import inline_schemas

        return getattr(inline_schemas, name)
    if name in {"TypeSchemaResult", "validate_type_schemas"}:
        from kora.ir import type_schemas

        return getattr(type_schemas, name)
    if name in {"TypeDeclarationResult", "validate_type_declarations"}:
        from kora.ir import type_declarations

        return getattr(type_declarations, name)
    if name in {
        "DiagnosticCollection",
        "DiagnosticCollectionError",
        "DiagnosticCollector",
    }:
        from kora.ir import diagnostic_collection

        return getattr(diagnostic_collection, name)
    if name in {"GraphLinkResult", "validate_graph_links"}:
        from kora.ir import graph_links

        return getattr(graph_links, name)
    if name in {
        "CommandResource",
        "NetworkPolicy",
        "McpServer",
        "BranchConfig",
        "FanOutConfig",
        "Workspace",
        "CodingOptions",
        "CommandConfig",
        "EventSelector",
        "SubagentConfig",
        "AgentConfig",
        "NodeLimits",
        "SensorPoll",
        "HumanInputBinds",
        "SubgraphNodeConfig",
        "WaitEventConfig",
        "Retry",
        "BranchCase",
        "TimerConfig",
        "HumanInputConfig",
    }:
        from kora.ir import config

        return getattr(config, name)
    if name in {
        "CustomTypeContract",
        "TypeContract",
        "BuiltinTypeContract",
        "TypeBehavior",
    }:
        from kora.ir import contracts

        return getattr(contracts, name)
    if name in {"IrJsonObjectField", "IrJsonValueField"}:
        from kora.ir import data

        return getattr(data, name)
    if name in {
        "OutputDecl",
        "SubgraphOutput",
        "IrSourceLocation",
        "OutputTarget",
        "TargetConfig",
        "InputRef",
        "ParameterTarget",
    }:
        from kora.ir import declarations

        return getattr(declarations, name)
    if name in {"inspect_ir_root", "GraphDocument", "Provenance"}:
        from kora.ir import document

        return getattr(document, name)
    if name in {"render_ir_json", "export_ir"}:
        from kora.ir import export

        return getattr(export, name)
    if name in {"ToolPolicy", "ErrorClass"}:
        from kora.ir import node

        return getattr(node, name)
    if name in {"ToolPolicyResult", "validate_tool_policies"}:
        from kora.ir import tool_policies

        return getattr(tool_policies, name)
    if name in {
        "Concurrency",
        "RuntimeSection",
        "SecretsSection",
        "ProviderRetry",
        "Retention",
    }:
        from kora.ir import runtime

        return getattr(runtime, name)
    if name in {
        "CommandNode",
        "SubgraphNode",
        "BranchNode",
        "GraphBody",
        "HumanInputNode",
        "Subgraph",
        "WaitEventNode",
        "Node",
        "TimerNode",
        "FanOutNode",
        "AgentNode",
        "Graph",
    }:
        from kora.ir import topology

        return getattr(topology, name)
    if name in {
        "Trigger",
        "GraphTrigger",
        "WebhookAuth",
        "WebhookTrigger",
        "ManualTrigger",
        "CronTrigger",
        "SensorTrigger",
    }:
        from kora.ir import trigger

        return getattr(trigger, name)
    if name in {
        "StructuredOutput",
        "StructuredOutputValidationError",
        "canonical_structured_output",
        "parse_structured_output",
        "parse_structured_output_json",
        "require_structured_output_revision",
        "structured_output_digest",
        "summarize_structured_output",
    }:
        from kora.ir import structured_output

        return getattr(structured_output, name)
    if name in {
        "AgentSession",
        "AgentSessionValidationError",
        "canonical_agent_session",
        "agent_session_digest",
        "parse_agent_session",
        "parse_agent_session_json",
        "require_agent_session_revision",
        "summarize_agent_session",
        "verify_agent_session_transcript",
    }:
        from kora.ir import agent_session

        return getattr(agent_session, name)
    if name in {
        "CommandResult",
        "CommandResultValidationError",
        "canonical_command_result",
        "command_result_digest",
        "parse_command_result",
        "parse_command_result_json",
        "require_command_result_revision",
        "summarize_command_result",
        "verify_command_result_captures",
    }:
        from kora.ir import command_result

        return getattr(command_result, name)
    if name in {"PreviousAttempt", "PreviousAttemptValidationError"}:
        from kora.ir import previous_attempt

        return getattr(previous_attempt, name)
    if name in {"VcsRef", "PrincipalRef"}:
        from kora.ir import vcs_ref

        return getattr(vcs_ref, name)
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
