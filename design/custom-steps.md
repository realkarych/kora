# Deterministic steps on a worker

A team can install an extension to check a score or record it in a service. A graph names the step and its exact version. The installation pins the implementation and decides which workers, graph versions and nodes may use it. The control plane must never import the implementation, accept source from a graph or run a command supplied by a caller.

This slice provides the [step contract](../src/kora/protocols/step.py) and the [worker registry and executor](../src/kora/engine/custom_steps.py). It leaves graph admission, worker registration over HTTP, scheduling, durable attempt storage and CLI and MCP exposure to the integration layer. The existing built-in command restrictions still apply. Evaluators can use the same executor. Privileged publication stays in the approval and publication flow.

## Personal modules

The [Personal integration](execution.md#personal-extensions) uses the same stdin envelope and effect names with the local process gate. A private installation binds the source digest to a graph version and top-level node. Owner-installed secret aliases are scoped to that same pair. The run and node determine a single node instance in this profile. The machine owner manages local file and network permissions. Modules execute with the service account's privileges.

See the [graph and modules](../examples/personal-extensions/README.md) for a complete deployment. The registry contracts below describe separately installed workers.

## Installation and preflight

1. Install a trusted extension on the worker. Its self-contained Python module uses the standard library. Record its provider name, SemVer including any prerelease and build identifiers, and the SHA-256 of the exact file bytes as a Kora digest. The worker operator supplies the local absolute path and trusted contract to `InstalledStep`. Discovery alone grants no permission.
2. Declare a `StepContract` with one effect, required worker capabilities and the exact `secret://` references the step needs. The input and output schemas describe JSON objects. Every object must set `additionalProperties` to false. Give each field a type and each array an item schema. The supported Draft 2020-12 subset covers properties, required fields, typed arrays, length and item bounds, numeric bounds, constants, enumerations, titles and descriptions. Unknown keywords and references fail registration.
3. Allow a `StepTarget` explicitly with a `StepBinding` for the namespace, graph version, node and full pin. Grant only the capabilities and secret references needed there. Provision the corresponding runtime and network policy. Grant no outbound access by default. The worker runtime must enforce host restrictions outside Python. The subprocess separates processes and limits their resource use. File and network isolation belong to the surrounding runtime. Install only reviewed code that stays in its process group.
4. The worker resolves credentials through its authorized secret provider into a live `SecretScope`. Pass those values as `StepSecrets` and release the caller-owned scope after execution. Each required reference must be granted and resolve to a nonempty value owned by this scope. The [request encoder](../src/kora/protocols/secret_value.py) checks ownership and scope lifetime again before writing the declared secrets to the input payload. The command rule of `NamespaceSecretPolicy` rejects secrets on an unenforced runtime when the namespace requires enforcement.
5. Route only to a worker whose `advertised()` includes the exact target. Run `preflight()` before admission. It returns `step_unavailable` on any mismatch. Execution repeats the checks before each attempt, reads a bounded regular file without following a final symlink and runs a private copy of the verified bytes. Changing the installed file after preflight cannot substitute new code.

## Process contract

The worker launches the isolated Python interpreter with site initialization and bytecode writes disabled, an empty inherited environment, a fresh working directory and a new POSIX process group. Standard input carries one UTF-8 JSON object with the validated `input`, a `step_idempotency_key` string and a `secrets` object keyed by approved references. Only declared secrets enter the pipe. The program writes a single UTF-8 JSON object to standard output and exits with zero on success. A business refusal exits with a nonzero status.

The worker discards standard error. It keeps raw streams, credential values and arguments out of evidence. It checks canonical JSON for registered secret spellings and known credential patterns, including after decoding escapes. A matching result cannot become an artifact. Extensions must never copy credentials to files, encode them into results or forward them to unapproved destinations.

`StepLimits` defaults to 30 seconds per attempt, 1 MiB each for the entire request and response and two attempts. Upper bounds are one hour, 1 MiB per direction and 100 attempts. An overflowing response stops execution. On timeout, cancellation or completion the worker terminates the process group, drains the pipe, reaps the direct child and removes its private directory. A cancellation event produces `cancelled`. Cancelling the enclosing Python task propagates cancellation after cleanup.

## Outcomes and recovery

| Result | Meaning | Automatic retry |
| --- | --- | --- |
| Success | Zero exit and one valid, safe output object | No |
| `input_invalid` | Malformed, sensitive, oversized or schema-invalid input | No |
| `step_unavailable` | Missing or incompatible installation, grant, capability, runtime or credential | No |
| `step_failed` | Business refusal or unsuccessful process exit | Eligible effects only |
| `timeout` | Attempt reached the time limit | Eligible effects only |
| `cancelled` | Cancellation requested | No |
| `output_invalid` | Oversized, malformed, sensitive or schema-invalid response | No |

Only `read_only` and `idempotent_write` can retry. A writer must deduplicate on the supplied key in the same transaction as its effect. The key hashes a canonical tuple of protocol revision, namespace, graph version, node, run, node instance and full step pin. Callers must keep inputs and instance identity fixed across retries. Distinct loop iterations use distinct node instances.

Each dispatched attempt returns its number, pin, effect, key and outcome in `StepResult.attempts`. The caller must retain this evidence. A failed `non_idempotent_write` sets `requires_review` and never retries, even on timeout. A scheduler integrating this executor must durably record dispatch before launch and keep an unconfirmed write pending review after worker loss. The worker cannot infer that a failed process made no external change.

The [offline tests](../tests/engine/test_custom_steps.py) install a [read-only score check](../tests/engine/step_fixtures/check_score.py) and a [SQLite score writer](../tests/engine/step_fixtures/record_score.py). The writer uses a primary key to deduplicate a committed write after losing its response.
