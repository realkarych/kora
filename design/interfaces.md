# Interfaces

## One operation, several clients

ADR-0002 places shared operations in the HTTP API under `/api/v1`. The [Python client](../src/kora/client/) carries requests for the [CLI](../src/kora/cli/) and [MCP tools](../src/kora/mcp/). The web client uses the API's OpenAPI model. Keep validation, permissions, state transitions and retry semantics consistent. A CLI preflight can improve an error message. Only the service can authorize a mutation.

The authoring machine owns local paths. Compile a graph there, then submit its serialized definition. A remote service must not interpret a client path as a server path. Stdio tools may have local capabilities that an HTTP-mounted tool cannot have.

## Trace a request

Use the [route declarations](../src/kora/api/routes.py) and the registered application as the inventory for a given build. A route in the source can still be unavailable in a particular installation.

| Intent | Boundary | Behavior to preserve |
| --- | --- | --- |
| Probe the service | `/healthz` | Report service health without exposing protected data |
| Inspect the schema | `/api/v1/openapi.json` | Respect the installation's access policy |
| Register a graph version | `/api/v1/namespaces/{ns}/graphs/{graph}/versions` | Validate, freeze and identify the accepted version |
| Start one run | `/api/v1/namespaces/{ns}/graphs/{graph}/runs` | Resolve an authorized version and record a replayable start |
| Follow history | `/api/v1/namespaces/{ns}/runs/{run}/events` | Return only authorized, ordered and bounded events |
| Inspect the signed-in session | `/api/v1/auth/current-session` | Return access state for the current principal |
| Operate a worker | Worker registration, claims, grants, heartbeats and usage | Recheck the worker and the exact scope of each operation |

### Start and replay

A request key identifies a delivery. A target key identifies the thing being worked on. A release identifies the graph to use. These values have different lifetimes.

Authorize the principal and namespace before returning a receipt. Persist the chosen version, identity and result of an accepted operation. If the client loses the response, resubmitting with the original key and equivalent input returns the original run. A changed request cannot silently borrow that receipt. Check for a valid replay before resolving a newer default graph. Apply overlap and backlog rules to new work.

For the MVP, interactive submissions, schedules and webhooks all need explicit delivery identity and bounded admission. One thousand different targets require independently addressable runs. Losing a response for one target must not create a duplicate or restart the other 999.

### Errors and read projections

Use the [structured error models](../src/kora/models/errors.py). Retain the machine-readable code, safe details and applicable request identity. Separate invalid input, denied access, conflicts, overload and an unknown outcome. A client must not present unavailable evidence as an empty successful result.

Apply namespace checks to every read, including later pages. Bind cursors to their request scope and stable position. Limit requested rows, bytes, work and in-flight reads. Reject an invalid position explicitly. A list or event envelope does not authorize fetching the transcript, credentials or raw artifact body.

## Changing an operation

Keep the request and response models, [API registration](../src/kora/api/application.py), client, CLI, MCP, affected console views and parity tests together. Regenerate affected clients through the existing tooling. Check both success and refusal through each public surface. Internal worker operations remain service operations.

See [manual-trigger tests](../tests/api/test_trigger_route.py), [start receipts](../src/kora/engine/start_replay.py), [event queries](../src/kora/api/run_event_query.py) and [console session handling](../src/kora/api/console_sessions.py).
