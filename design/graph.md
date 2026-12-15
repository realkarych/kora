# Graph definitions

## Author, compile, release

Version the graph, test cases and checks together in Git. Supply task data at run time. A graph can work entirely on data or services without checking out a target repository. A release identifies the exact compiled definition used by each run. Changing the default release affects subsequent starts. Already accepted runs retain their release.

ADR-0006 separates graph authoring from execution. The [example](../examples/walking-skeleton/graph.py) declares an agent, a command and an approval. The `>>` operator expresses dependency order. Use the [compiler command](../README.md#try-the-compiler) to inspect the JSON result. The example checks wiring only. Its command prints a value and proves nothing about the agent's summary.

The authoring tool lowers supported Python syntax into intermediate representation (IR). A YAML or JSON serialization is data. The control plane validates an incoming document independently and never imports a submitted graph as Python. The [Python parser](../src/kora/dsl/syntax.py) currently requires `repo` and `rev` fields, local execution, Git and an agent → command → approval sequence. These prototype constraints prevent expressing the feedback graph as designed. A kind appearing in the [IR schema](../knowledge/specs/ir.schema.json) is insufficient evidence that the installed worker can execute it.

## Choosing a step

An agent step specifies the task, available tools and expected outputs. The agent chooses how to do the work through its harness. A run can end with an answer, a saved artifact or an action in another system. A checkout, patch, approval or pull request belongs only to a graph that calls for it.

| When the workflow needs | Intended IR construct |
| --- | --- |
| A solution that requires judgment | `agent` with an explicit harness, allowed tools, inputs and expected outputs |
| A reproducible operation such as a benchmark | `command` with defined arguments, inputs, exit handling and artifacts |
| A person to decide about a particular result | `human_input` with an authorized reviewer and expiry behavior |
| An external signal or elapsed time | `wait_event` or `timer` with a bounded wait |
| Selection based on checked data | `branch` and a checked expression |
| Several independent candidates within one job | Parallel dependencies or bounded `fan_out` |
| A reusable part of the same workflow | `subgraph` |

ADR-0012 keeps deterministic work in commands. Run a Python function through a worker-side command when appropriate. Keep arbitrary application code out of the scheduler. The [function-node question](README.md#decisions-to-confirm) matters if graph authors need to ship new Python code with each release.

Two parallel candidates belong to one run when they compete for one decision. A thousand queries with independent outcomes use a thousand ordinary runs of the same release. Concurrency is bounded separately. A user can cancel one query without invalidating another.

## Data flow

Declare the producing node and type of each input. Reject unknown references, cycles, incompatible types and paths that require unavailable outputs. Validate configuration after inheritance, including the selected provider capabilities. A node may narrow the enclosing tool policy. A graph cannot turn an unsupported restriction into an advisory setting.

In the feedback graph the agent returns topics and message IDs. The command checks each ID against the input file and counts distinct customer IDs per topic. It saves the report as the result.

For the SQL example preserve the baseline snapshot identity, the candidate revision, comparison result and bytes scanned for each attempt. Compare rows including multiplicity. A successful process exit by itself does not certify row equality. Reject missing measurements, changed results and savings below the stated threshold. Select among the remaining candidates using measured bytes. A graph author must specify the behavior for ties and an empty qualifying set.

A reviewer who finds a lost order adds a regression input to the graph's tests and ships a new version. Earlier runs keep their original evidence. The stronger test applies when a run selects the new version.

## Validation

Validate the document envelope before evaluating its contents. Resolve the complete type and schema closure under fixed bounds. Freeze the definitions needed for later validation with the deployed version. Limit reference resolution to declared sources. Never fetch arbitrary schemas on demand. ADR-0027 requires the same effective checks across authoring, deployment and execution. A provider validating an isolated fragment cannot establish the validity of the whole output.

### Data bounds, cost and evaluation

The [CEL checker](../src/kora/cel/) computes estimates from types and data bounds. The [evaluator](../src/kora/cel_eval/) runs checked expressions. Reject missing required bounds, excessive estimates and values that violate their checked envelope. Stored estimates belong to the execution semantics used for that release. Changing the charging rules or data bounds after durable use requires a distinct semantics identity.

The steps budget is **100,000,000,000,000 logical charge units**.
The memory budget remains **16 MiB (16,777,216 logical estimated bytes)**.
These are logical limits. Neither measures wall time or process RSS.

The observed coarse regression target is **100 ms per evaluation interval** on the reference CI runner. The historical comparison said each interval must be at most 100,000,000 ns. Preserve every timing observation and flag exceedances as diagnostics. Run ten cases in fresh children, with one cold miss and three warm hits each. Measure binding through delivery, including compilation on a miss. Keep exact result, resource and logical assertions, ten-second child deadlines and the 240-second suite watchdog.

### Evaluation errors

An invalid condition is a visible failure. Never treat evaluation failure as a successful check, a false value or authorization for a fallback action. Preserve the expression location and a safe diagnostic. The [cost regression tests](../tests/cel/test_cel_cost_regression.py) read the preceding budget and compare it to the implementation.

## Contract sources

- [Compiled graph schema](../knowledge/specs/ir.schema.json), [scenario schema](../knowledge/specs/scenario.schema.json) and [worked inputs](../knowledge/specs/examples/).
- [Artifact schemas and vectors](../knowledge/specs/artifacts/) and [IR tests](../tests/ir/).
- [Deployment route](../src/kora/api/graph_deployment_route.py) and [version registration tests](../tests/api/test_graph_deployment.py).

### Schema navigation

Check the definition of a node's trigger rule when changing readiness. The eight declarations belong to [agent](../knowledge/specs/ir.schema.json#/$defs/AgentNode/properties/trigger_rule), [command](../knowledge/specs/ir.schema.json#/$defs/CommandNode/properties/trigger_rule), [human input](../knowledge/specs/ir.schema.json#/$defs/HumanInputNode/properties/trigger_rule), [event wait](../knowledge/specs/ir.schema.json#/$defs/WaitEventNode/properties/trigger_rule), [timer](../knowledge/specs/ir.schema.json#/$defs/TimerNode/properties/trigger_rule), [branch](../knowledge/specs/ir.schema.json#/$defs/BranchNode/properties/trigger_rule), [fan-out](../knowledge/specs/ir.schema.json#/$defs/FanOutNode/properties/trigger_rule) and [subgraph](../knowledge/specs/ir.schema.json#/$defs/SubgraphNode/properties/trigger_rule) nodes.

Use [target identity](../knowledge/specs/ir.schema.json#/$defs/TargetConfig) and [overlap](../knowledge/specs/ir.schema.json#/$defs/Graph/properties/overlap) when changing admission. Use [fan-out](../knowledge/specs/ir.schema.json#/$defs/FanOutConfig) and [collected outputs](../knowledge/specs/ir.schema.json#/$defs/OutputDecl/properties/collect) for expansion and aggregation. Verify the declared [timeout](../knowledge/specs/ir.schema.json#/$defs/NodeLimits/properties/timeout) before changing deadline inheritance.
