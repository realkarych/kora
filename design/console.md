# Console experience

## The operator's question

A maintainer opens a run because one query dropped rows. They should be able to locate the failed check, see both proposed patches, identify the exact dataset and decide whether to retry. The path back to the same query and run must survive a reload.

ADR-0015 makes the graph the primary inspection view. Authors edit the graph in Git. The console is for finding work, following it, understanding a decision and intervening when required. Preserve that distinction when adding controls.

## Current surface

The [app](../web/src/App.tsx) has a [session panel](../web/src/SessionPanel.tsx), a [known-run page](../web/src/RunPage.tsx), a [timeline](../web/src/RunTimeline.tsx) and an [event inspector](../web/src/EventInspector.tsx). These locate the implemented views. The wider navigation and decision flow below are design targets.

## Navigation and actions

| View | Primary question | Content and next action |
| --- | --- | --- |
| Graphs | What can our team run? | Namespace, graph, release and latest activity. Select a graph and inspect its required inputs |
| Graph | Where is work blocked? | Stable left-to-right layout, selected version and run. Open a node for inputs, checks, attempts, artifacts and spend |
| Runs | Which invocation matters? | Filter by graph, target, state and time. Keep the selection when returning from a run |
| Target | What has happened to this query? | Runs across releases for one target. Retain separate attempts and links to external changes |
| Review | Exactly what would I approve? | Diff, commit, evidence, costs and missing facts first. Generated explanation second. Approve or reject with feedback |
| Approvals | Who needs a decision? | Pending requests visible to the current principal, remaining time and a link to the review |
| Cost | Where did the budget go? | Totals by run and attempt, failed branches, model, cache coverage and unknown amounts |
| System | Why is eligible work waiting? | Worker availability, limits, queue and recovery state at the permitted scope |

A run URL identifies the namespace and run. Never put credentials or unbounded payloads into a link. Preserve the user's focus and scroll position when opening details. Keep the selected run stable when a newer one starts. An empty graph definition, no runs, no matching filter, inaccessible data and a connection error need different messages and recovery actions.

## State and motion

| Meaning | Color and shape | What the reader needs |
| --- | --- | --- |
| Not started or inactive | Gray dash, skip or cancellation symbol | Why there is no active attempt |
| Running or waiting on a system | Blue dot | Active step, queue reason, backoff or deadline |
| Waiting for a person | Amber ring | Required decision and expiry |
| Succeeded | Green check | Result, evidence and next step |
| Failed | Red cross | Cause and available recovery action |

Always pair color with a shape and a state word. Preserve the underlying reason. A cancelled run can still have work awaiting cleanup. Show it. Keep node locations steady while events arrive. Avoid blinking indicators, layout jumps and animations that suggest progress when a worker is waiting.

Use IBM Plex Sans for interface facts, Mono for commands, IDs and revisions, and Serif for model prose. Retain a textual distinction between evidence and narrative even when fonts fail. Support light and dark appearances, keyboard navigation, visible focus and readable contrast. Consult the [stylesheet](../web/src/index.css) for active tokens and the [browser suite](../web/tests/browser/) for current behavior.

## Review and recovery

1. A reviewer opens the exact immutable patch and the measurements that support it. Show failed alternatives as well as the selected one. The SQL example must make the missing 13 rows discoverable even though the winning patch passed.
2. If the patch or evidence changes, mark the old review stale and require the [matching approval](trust.md#approving-the-actual-result). Never silently switch a decision to the new revision.
3. Before a retry, show which attempts will run, which dependent outputs are affected and which results survive. Before cancellation, distinguish requested cancellation from confirmed resource release.
4. After a lost connection, recover the saved position. Preserve visible history and label it stale while reconnecting. Show access loss, a failed read and a missing retained artifact separately. Never infer success from an empty response.

## Operator scenarios

- An engineer with console access and no database access explains why a change was ready, where it waited and why a later push invalidated its approval. Verify the displayed revision and protected checks, not just the final state label.
- An operator investigates a missing worker and an ambiguous publication through public operations. Show which execution still owns resources and which external observations are conclusive. Retry or cancel only when authorized. Verify the original external effect before releasing the hold.
