# External event waits

A Telegram reply can clarify which service to repair. A CI completion can
supply the result of a pipeline. Each signal supplies data to one existing
run. Only [Inbox review](execution.md) can authorize a publication.

## Engine boundary

The [wait engine](../src/kora/engine/wait_events.py) accepts an admitted
running run, a ready top-level `wait_event` node with no attempt, and a
validated `WaitEventSpec`. It never starts a run or claims a worker. This
slice provides engine preflight, correlation, scheduler wakeups and run
cancellation. The installed graph profiles still restrict deployment.
Connecting graph authoring, HTTP ingress, clients and the console to this
engine is separate work.

The caller supplies installation discovery and namespace bindings to
`preflight_wait_event` before launch. Opening repeats the checks. A logical
channel needs exactly one binding to a discovered provider, an allowed
sender and an allowed chat or repository. The required UTC-normalized
deadline must be in the future and within the binding's time limit.
The graph supplies a closed object schema for the event output and the
existing `on_expiry` choice of `fail` or `skip`. The server holds the
adapter key. Neither the graph nor the incoming message can select a key.

## Registration and delivery

1. Under the run writer lock, call `open_wait_event` and commit before
   sending the request to the adapter. The result includes a fresh random
   wait token. Keep it in the adapter's private correlation state. The
   database stores a digest bound to source and sender. A Telegram key
   contains the chat and thread IDs. A CI key contains the repository and
   pipeline ID.
2. The adapter authenticates its upstream and signs the normalized
   `WaitDelivery.signed_bytes()` with HMAC-SHA256. This internal envelope
   includes namespace, channel, source, sender, correlation key, token,
   delivery key and payload. The correlator verifies the binding, signature,
   exact registered sender and route, run authority and payload schema.
   A refusal returns only false. No caller supplies a run ID or wait ID.
3. Use `buffer_early=True` when the adapter may answer during setup. One
   validated payload of at most 16 KiB can occupy the reserved slot. Call
   `activate_wait_event` when setup completes. The running-run sweep also
   activates the slot after five seconds or at the deadline, whichever is
   earlier. A timely receipt survives a delayed sweep. Without a receipt,
   the original deadline still applies. Unregistered messages take no space.
4. A successful resolution stores the typed value in `wait.observation.event`,
   marks the node successful and schedules the same run. The caller must
   commit the transaction before acknowledging the delivery. A repeated
   identical envelope receives the same acknowledgement. Reusing the
   delivery key with changed content fails.

## Durable records and races

[Storage](../src/kora/db/wait_events.py) uses the existing SQLite and
PostgreSQL schema. The primary key of `wait` is the wait ID. Kind `event`
is already recognized by run observation. The subscription holds the
typed key, channel, source, sender, schema, deadline and expiry policy.
The indexed wake time tracks the next scheduler action.

The unique index on `inbound_event(namespace_id, name, idempotency_key)`
implements the route index. The name is `kora.wait.route:` plus the channel
and the key is the SHA-256 digest of the canonical typed correlation key.
The route ID equals the wait ID. A second live registration for the same
tuple fails. Closing deletes only the reservation. Reusing the route
requires a fresh token. A separate `kora.wait.delivery:` name scopes the
durable delivery key and envelope digest. `event_evaluation` links that
receipt to the wait. These records have no start outcome.

Delivery, activation, timeout and cancellation serialize on the run lock.
The first accepted receipt and the resulting state transition commit
together. The scheduler rechecks a discovered timer under that lock.
At deadline equality an unfilled wait expires, records the timeout branch
and fails or skips the node. Run expiry takes precedence. Cancellation
closes the route and clears any buffered value in the run transaction.
The lifecycle events are `wait.opened`, `wait.resolved`, `wait.timed_out`
and `wait.cancelled`. They omit payloads, tokens and delivery credentials.

An event requires a matching event node and excludes nodes with an
approval request. It never changes an Inbox decision or creates an
approver. The [publication check](../tests/engine/test_draft_change_request.py)
delivers the text “approve” alongside a pending bound approval and verifies
that the draft publisher refuses to write.

Run the [offline scenarios](../tests/engine/test_wait_events.py) with
both local database fixtures.

```sh
KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest \
  tests/engine/test_wait_events.py \
  tests/engine/test_draft_change_request.py::test_telegram_cannot_answer_bound_inbox_or_publish \
  tests/architecture/test_import_layers.py
```
