# Console experience

## The operator's question

What did the run produce, and why? Open a feedback report and trace a count to the messages behind it. For a query that dropped rows, find the failed check, identify the dataset and compare both patches. Keep the selected run and target across reloads.

ADR-0015 makes the graph the primary inspection view. Authors edit the graph in Git. The console is for finding work, following it, understanding a decision and intervening when required. Give each screen one primary task and reveal details on request.

## Kora logo

The two paths between the bison's horns meet at one node, like the two agents feeding the comparison step in [compare matches](../examples/compare-matches/graph.py). The [console logo](../web/src/KoraLogo.tsx) uses a compact drawing in the header and follows the selected theme and system contrast settings. The [tab icon](../web/src/brand/favicon.svg) uses a simpler 16-pixel drawing. Both ship in the console bundle without extra image requests. The README uses the full [light](../web/src/brand/kora.svg) and [dark](../web/src/brand/kora-dark.svg) versions.

## Current surface

Use the [session panel](../web/src/SessionPanel.tsx) to browse published graphs, [find runs](#runs-and-target-history) and open reviews. The [run page](../web/src/RunPage.tsx) brings together the [version graph](#following-a-run-on-the-graph), [timeline](../web/src/RunTimeline.tsx), [event inspector](../web/src/EventInspector.tsx) and run actions. The wider navigation and decision flow below are design targets.

In server mode, `GET /` redirects (`303`) to `/console/session`. When serving console HTML, the API injects `<meta name="kora-auth-mode" content="oidc" />` when team OIDC sign-in is active or `"local"` in personal mode. When signed out, team mode displays a **Sign in with OIDC** link to `/api/v1/auth/oidc/login`; personal mode keeps the `kora open` command and does not render that link. Static Vite previews omit the meta tag and default to `"local"`.

On a [personal Mac](interfaces.md#open-a-saved-run-on-a-personal-mac), run `kora open` to sign in or `kora open run_ID` to open a run. The default console uses `http://127.0.0.1:<port>`. Safari can open the single-use link without a certificate prompt. Only the default HTTP console accepts Safari’s [direct navigation](trust.md#namespace-roles) when the macOS browser handoff omits `Sec-Fetch-User`. Configuring TLS switches the console to HTTPS and requires `Sec-Fetch-User: ?1` for sign-in links.

If a single-use link opens an HTTP 403 page over HTTPS, the browser may have omitted the user activation header. For a personal session, use a default browser that sends `Sec-Fetch-User: ?1` on direct navigation and request a fresh link with `kora open`. Keep the single-use URL private. A team member can sign in through the OIDC page instead.

When a run link is invalid, use **Go to your session** to find the run by namespace or ID. For a signed-out team run link, OIDC takes you to **Your session**. Reopen the original link after signing in. In personal mode the console shows the terminal command for that namespace and run.

The [browser clients](../web/src/api/runEvents.ts) use the page’s own origin. The exact `oidc` marker requires HTTPS and allows a team DNS name or IPv4 address. Personal mode, a missing marker and other values require `127.0.0.1` and allow HTTP only with an explicit port. Explicit ports must be in the range 1–65535. The separate bearer client for run events accepts only `http://127.0.0.1:<port>`.

The [session client](../web/src/api/currentSession.ts) reads `kora_csrf` only on personal loopback HTTP. On HTTPS it always requires `__Host-kora_csrf`. A missing or duplicate CSRF cookie prevents use of the session. Signing out clears the matching [cookie pair](trust.md#namespace-roles).

When a current session, event or result read returns HTTP 401, the console clears the signed-in view even if the bounded body read fails. A superseded read cannot sign out the current view. Diagnostics use local messages and show validated request IDs, including the ULIDs issued by personal and team servers. IDs containing the session's CSRF value are omitted.

In the personal and team consoles, POST and DELETE requests use `strict-origin` so WebKit sends the exact Origin on HTTP and HTTPS. These requests stay on the same origin and refuse redirects. Reads and navigation keep the page’s `no-referrer` policy.

### Finding work in a namespace

**Your session** keeps theme and sign-out controls in the header while access loads. Use the arrow keys to switch between System, Light and Dark. In forced colors the theme selector uses native radio buttons. Each namespace row groups **Graphs**, **Runs**, available review queues and **Open run by ID** under **Actions**. The **Transcripts** column reports the grant separately. The [header](../web/src/ConsoleNav.tsx) keeps the current namespace and highlights the active section. Use its name to return to the session. The header offers review queues only when the service advertises them and the current page of access confirms the grant. Team pages recheck these links when you change sections or return to the window. During a submission, the namespace and section buttons are unavailable. The server checks each request independently.

If the account has no readable namespaces, check which account is signed in. A team member needs Viewer access. After the grant changes, choose **Refresh access** to load the first page again.

### Reviewing a team result

The session response marks the eligible namespace on the current page with `X-Kora-Inbox`. The server authorizes each request independently. Returning to the window hides the review and its decision buttons while Kora rechecks access and reloads the question. From run history, Kora first verifies that the run still awaits the same question. Feedback stays in memory and returns only for the same session, namespace, run, question and unexpired revision. Closing the review or losing access discards it.

On **Your session**, choose **Inbox** beside the namespace. Servers that offer only the unbound Inbox also support **Review in Inbox** on a waiting run. The [review](../web/src/Inbox.tsx) shows the question, remaining time, saved JSON, cost and coverage. Expand **Run usage** and **Versions and SHA-256 digests** to inspect the measurements and their sources. Kora checks the output schema and saved bytes. The person judges the answer's quality.

For [checked reviews](../examples/checked-review/README.md), compare the proposed topic and quote with the full original message. The first exact match is highlighted. **Quote sources** identifies the input, output and report. **Inspect attempt** opens the run and selects that attempt when it appears on the authorized page. A literal match does not establish that the topic is correct. The same evidence appears on each side of a checked evaluation, alongside its expected topic. Evaluation decisions apply to the candidate only.

On a run page, **Refresh question** rereads only the question attached to that run. To review a different run, choose **Your session** and open **Inbox**. The question and saved result must match the run ID and graph version in the selected queue entry or run history before the console offers a decision.

A 403 on the saved result closes the review and clears the draft as soon as the status arrives, even if the response body is unreadable. A malformed response alone does not revoke review access. The run history stays available, and the next session check can restore the option to review. A refusal from Inbox alone can reflect missing approval rights and does not sign the reviewer out.

Opening a question moves keyboard focus to its heading. Tab to read the saved JSON in a named scrollable region. When the JSON is taller than the region, a note below it says that more follows. **Expand full JSON** removes the height limit and **Collapse JSON** restores it. The toggle keeps keyboard focus and stays in view through both changes. The JSON view escapes directional controls and line and paragraph separators, just like the run result. Changes to the countdown stay outside live announcements. Loading, errors and receipts take focus when they replace the focused question. If focus is elsewhere, the Inbox leaves it there and announces errors and receipts without scrolling.

Press Escape to discard unsent feedback and return to the list or to **Review in Inbox** on the run. Returning to the list reads the originating page again and restores the row and scroll position when the question remains. If the row disappears, focus moves to the list heading. If a decision cannot be confirmed, check the run before answering again. A stale response can mean a changed result, expired question or previous answer. The console reports that uncertainty without interpreting server message text.

While **Sending decision** is visible, the review ignores Escape and disables its close and refresh controls. Signing out still clears the view. If delivery is uncertain, the standalone Inbox links to the run identified by the reviewed evidence. A refusal of access does not expose that link. Checking the run never resubmits the decision.

Add feedback if needed. **Approve and finish** completes the run and makes its saved result available. **Reject** fails the run. Neither action publishes anything. The server closes the question after an hour even if nobody opens it. A changed result, expired question or earlier answer prevents submission. Reopen the list before acting on any new request.

### Commit reviews

Queue rows identify the repository, branch and exact bound commit. For unusually long references, open the review to read the full names. A matching observation describes the last recorded head. It does not verify the current branch or establish that checks passed. A moved candidate takes precedence over earlier observations.

When the server sets `kora-bound-inbox` to `enabled`, **Your session** offers [Commit reviews](../web/src/BoundInbox.tsx) beside namespaces with transcript access. The [commit-bound Inbox](interfaces.md#review-a-commit-bound-approval) also requires Viewer and approval access. On servers with both queues, a waiting run directs reviewers to **Your session** to find the run ID in **Inbox** or **Commit reviews**. The timeline cannot identify the queue from a node ID.

Choose **Back to session** from the queue to switch namespaces. The console discards the cached access list and checks your current grants before showing namespace actions again.

The queue opens on **Pending**. Choose **Approved**, **Rejected**, **Expired**, **Invalidated** or **All** to inspect other requests. Open a row to compare the bound commit (`bound_commit_sha`) with the last observed head. The console checks that the request, run, graph version and bound commit match the selected row on every read. The [review](../web/src/BoundEvidence.tsx) shows the repository, branch, base commit, producer, diff statistics and changed paths when supplied in `target_ref`. Expand **Revision and cost evidence** to check the revision and any cost snapshot.

The SHA-256 digests in `bound_digests` identify evidence. They do not show whether checks passed. Under **Bound evidence**, choose **Open run history (new tab)** to inspect the run in the same namespace. If the run saved a report, choose **Show run artifacts** and open the report. Compare its payload digest with the corresponding digest on the review. Choose **Show external actions** to check the recorded draft PR status.

In the [SQL example](../examples/sql_orders/graph.py), open **winner · StructuredOutput** from `select_winner`. For a complete two-query [selection report](../examples/sql_orders/compare.py), **Reported comparison** shows the saved selection, qualification flags, missing and extra rows, row counts and bytes read. The new join reads fewer bytes but loses 13 rows in the sample. The table repeats the recorded values without running the checks or selecting a winner. **JSON preview** keeps the original numbers, snapshot and query revisions. Other report shapes use the JSON view alone.

The review links to a commit only when `commit_url` exactly matches `https://github.com/{owner}/{repo}/commit/{bound_commit_sha}` for the validated repository. A comparison requires `compare_url` to match the same repository with the path `/compare/{base_commit}...{bound_commit_sha}` and a full hexadecimal base SHA. The review omits unverified links and the supplied pull request URL.

**Approve commit** lets the step succeed and the run continue. **Reject** fails the step. Neither confirms publication. Before submitting a decision and optional feedback, the console rereads the request. It sends the displayed revision only if the evidence is unchanged, the target is available and the request is still pending and unexpired.

After a receipt or an HTTP 409 refusal, the console rereads the request to show its recorded status. For `candidate_moved`, compare **Original bound commit** with **Last observed head** on the invalidated request. The decision cannot carry over to the new head. If the request is still pending after a refusal, choose **Refresh** and review the evidence before responding again.

Returning to the window hides the review during the access check. Keeping feedback and submitting a decision both require the same actionable request, revision and cost snapshot. When the console shows the original review JSON to preserve numeric precision, it compares that exact text on recheck. **Back to queue** or Escape discards the draft and rereads the original page, restoring focus and scroll position if the row remains.

### Staging a prompt

In the OIDC console open **Graphs**, select the working release and expand [Release candidates](../web/src/ReleaseCandidates.tsx). Inspect the protection revision, suite and rules digests and the latest trial receipts. On a [protected graph](interfaces.md#stage-a-team-release-candidate), a Viewer who also has Editor can paste the compiled JSON and choose **Stage for trial**. Keep a private copy of the JSON. The console checks the same session, graph, default, revision and current staging rights before sending. The launch form still uses the published version.

Returning to the window rechecks access and discards the draft. If that interrupts a submission, **Registration unconfirmed** stays visible after the refresh. Check the history before retrying. Kora never resubmits the draft automatically. The console rejects histories with duplicate IDs, trial numbers outside descending order or registration revisions newer than the graph's current protection revision.

### Reviewing a recorded evaluation

In the OIDC graph view for `support_topic`, expand [Evaluations and decisions](../web/src/Evaluations.tsx) below the launch form. The panel identifies the live default independently of the pinned form. Choose a staged trial and paste the two [frozen files](../examples/support-topic/evals/README.md). A separate decision maker checks the expected labels and confirms the plan. An Operator starts it and can stop further work. Refresh to see progress.

With Viewer and Operator access you can select a plan in **Saved evaluations** and choose **Start paired runs** for a confirmed plan or **Stop evaluation** for a running plan. Without transcript access the Console uses only the plan listing, including before the action and after saving it. It never requests a report. A decision maker requires the Operator role to use these controls.

Compare all planned passes with the complete-pair counts. Expand a case to see its input, labeling rule, expected topic, both original answers and links to the runs. Open the evidence, pricing and history disclosures for technical details. Actions reflect current server permissions. Enter a single-line reason for confirmation, stop and decisions. Escape closes an idle decision form and returns focus to the action that opened it. Correct invalid text in place without leaving the report.

The Console rechecks the exact plan and selection before acting. Release and rejection also require an unchanged report digest. Progress can change while stopping. Proposals and rollback recheck the listing independently of the open report. A 409 while reading expired evidence clears the detail and reloads the listing. Lost access clears sensitive content. After an interrupted action inspect the saved receipt before retrying. Rollback changes future unpinned starts only. Accepted work, active version pins, open forms and weekly bindings retain their versions.

### Working with synthetic tickets

On the original recorded classifier choose **Plan experiment** on a passing report. The full-width [experiment view](../web/src/Experiments.tsx) opens separately from the launch form. Choose **Experiments** to deliver, pause or inspect a series and **Blind labels** for the designated reviewer. Use the opaque item ID to distinguish identical messages when correcting a label. Judge the first message before reading earlier evaluations. Matching examples can bias your choice. Escape closes the view. Reopen it after changing tabs. A failed access check clears the data. Use **Retry same request** to recover an uncertain delivery. After the fixed cutoff the maker can **Seal report**. Review the [release rules and bounds](experiments.md) before returning to the paired decision.

### Starting a published graph

Sign in through OIDC or open the personal console with `kora open` and choose **Graphs** beside a namespace on **Your session**. [Published graphs](../web/src/GraphCatalog.tsx) lists each compatible graph's active default version. Choose a row to see that release. An empty page can still offer **Next page**. If the whole list is empty, publish a graph with `kora deploy` and choose **Refresh graphs**. If a publication or rollback changed the default before the form opened, reload the list and choose again.

**Filter graphs on this page** matches part of a graph name, ignoring case. The filter stays in the catalog while inspecting a release and paging. It does not query other pages. Choose **View runs** to see the namespace's run history for that graph across versions.

The [form](../web/src/GraphParameters.tsx) shows the pinned version and lists required keys, types and descriptions from the published schema. Expand **Published input schema** to inspect constraints and references. Enter JSON values, including double quotes around strings. Inside strings, use `\n` for line breaks and `\t` for tabs. For the weekly report, enter `[{"id":"M1","customer_id":"C1","text":"Late delivery"}]` in **messages**. For an open object or more than 32 fields, use a single JSON object. Before sending a request, the form checks all displayed fields together for missing required values, JSON syntax, declared types, string lengths, numeric bounds and allowed values. For a short list of allowed values, the inline error shows the JSON choices. For long lists or complex values, expand the schema. A parameter can match any of its declared types. The same rules apply to known keys in **Additional parameters**. Integer bounds and choices use the original integer tokens when the browser exposes them. The form reports the number of invalid fields when several need attention. The server validates the complete input, including nested rules and references. Local errors and `API003` rejections naming a displayed top-level parameter mark the field invalid, associate it with its inline message and bring the first invalid field and message into view with focus on the field. On short screens the invalid editor makes room for the alert. If both cannot fit, the top of the focused field stays visible. Other launch rejections focus the alert. Kora shows the bounded field path, rule and distinct expectation when available. Tab into the expanded schema to scroll it with the keyboard.

**Start run** pins the inspected version. The [session routes](interfaces.md#graph-access-from-the-console) keep browsing and starting separate. An accepted receipt opens the run page without reloading the console and moves keyboard focus to the **Run history** heading. Back returns to **Your session**. The latest event page follows progress automatically. Choose **Reload latest** to check immediately. Overlap skips have no run page. If delivery is uncertain, **Retry same request** resends the identical body and key. A 403 can arrive after the server records a run. In this case the console clears the form and warns the operator to check for an existing run. Starting again can create a second run.

**Back to graphs**, **Your session**, **Reload graphs** and the namespace and page controls in the header ask before discarding parameter text or an uncertain request, even if an interrupted access check has hidden the form. **Keep editing** preserves the draft and retry key in memory. Choose **Recheck access** to return to the form after an interruption. **Discard and leave** clears both. Empty forms with no uncertain request close immediately.

In the catalog and after **New run on default**, Kora asks before discarding a draft or uncertain request when the browser allows it to cancel Back or Forward. Otherwise the browser moves directly to the destination. By the time the console receives `popstate`, the browser has already changed entries. Kora never stores launch parameters or retry keys in browser history.

A 401 or 403 during submission or an access recheck discards the draft and retry key even when the response body is unreadable. A 401 requires a new sign-in. After a 403, check your access and look for the run in **Runs** before submitting again.

Returning to the tab hides the form while Kora checks the current default and access to the pinned release. The editable form keeps its draft, selected text and expanded schema without taking focus from another control. If publication or rollback changed the default, the form names both versions. Start the pinned version or switch to the new default. Switching asks before discarding a draft or an uncertain request. If you return during submission, Kora checks the default once the request settles and the form remains open.

If the graph service is temporarily busy (`503 API011`), retry the catalog, version or map read with its retry control. The console never retries a run submission automatically.

### Runs and target history

On **Your session**, choose [Runs](../web/src/RunList.tsx) beside a namespace. The [list](interfaces.md#find-runs) shows the newest runs first with local timestamps, the initiator and the pinned graph version. Choose **Refresh** for updates. Unlike an open run, the list does not poll. The compact version label uses the final six characters of the full version ID. Team mode adds the target filter, target history and graph service account. Use **Open run by ID** for a known run or **Published graphs** to start the first run. **Apply filters** matches graph, target and status exactly. Creation times include **From (UTC)** and exclude **Before (UTC)**. Choose a target in a row to clear the other filters and see its history across graphs and versions in this namespace.

Open a run and choose **Back to runs** to reread the same page with the applied filters. Reloading the run keeps this button when the saved list entry matches the run and namespace. The console restores the scroll position and focuses the selected run if it remains on the page. Otherwise it focuses the list heading. Each Runs entry in browser history retains the namespace, applied filters, cursor, selection and offset. Back, Forward and Reload validate these values and request the authorized page again. After **New run on default**, browser Back restores the originating run with **Back to runs**. Either that button or another browser Back returns to the filtered list. No filters or inspector selections appear in the URL. Choosing **Your session** clears the current selection.

When the window regains focus, both **Runs** and **Commit reviews** hide the current data and recheck access. The console restores the scroll position, open disclosures (including expanded JSON) and keyboard focus without moving focus away from a control you chose during the check. If the row with visible keyboard focus moves off screen, the console scrolls to it. If the row disappears, it brings the heading into view.

On a narrow screen, **Filters** opens the form above the first run. Applying valid filters closes the form and shows the active values, including the UTC bounds. **Clear filters** restores the full list. **Refresh runs** reads the current page with its applied filters and keeps unfinished edits in the form.

When the form differs from the query, a notice identifies the filters in use. Choose **Apply filters** to update the list. An invalid filter receives focus and shows the correction beside its field. On small screens, tap anywhere on a run card to open it. The target button still opens target history. Each row pairs the status with the creation time and keeps the full run and graph version IDs together.

### Following a run on the graph

Open a run to see the version it used, including after a change of default. The [map](../web/src/RunGraph.tsx) is read-only. Select a failed step to see the public reason, its inputs from other steps and the next steps. Use **Run inputs** or **Run artifacts** from the step or event inspector when available. If lineage is empty, look for summaries from earlier steps in the run artifacts. When the event page includes a failed step and access permits, open an artifact from this run and choose **Compare with run inputs**. Each comparison reads the inputs again. Where both complete previews contain supported message lists, the comparison identifies the unique IDs found on only one side. Compare other values manually. At 1024 CSS pixels or wider, the artifact preview and inputs appear side by side. On narrower screens, the inputs follow the preview. **Back to artifact** or Escape discards the inputs and returns to the same artifact. On the final step of a successful run, **View run result** focuses the saved output after Kora verifies the matching attempt. For a branch, **View branch decision** opens the event that named the targets. For a pending human review, **Open Inbox** and **Open commit reviews** lead to the available queues. Match the run ID and read the current question before deciding. **Inspect step and attempts** follows the instance into its recorded history. **Only this step’s events** filters the event list by instance and shows the matching count out of the page total. An upstream failure indicates a dependency prevented the step from running. Selecting another step, changing graph bodies or leaving the page clears the filter.

The browser loads the [version topology](interfaces.md#inspect-a-graph-version) only when the console advertises `kora-topology`. It requires the graph name, version ID and number on the event page to match. The map includes every node in the selected body, even steps without a recorded state. Select **Graph body** to inspect a named definition or a recorded call such as `loop@2`. A definition alone has no runtime state. A branch that can end an attempt shows **Fail this attempt** among its next actions.

The [layout](../web/src/graphLayout.ts) places producers to the left of their consumers, with each node after its deepest predecessor. Parallel nodes retain their order between reads. Incoming arrows meet a join at separate points and shrink at crowded joins. At a join, the map labels named inputs when the topology supplies them. **Depends on** lists the sources in declared edge order with their input names when available. When a step supplies several inputs to the same target, **Next steps** also shows the input names. Long map labels keep the end of the name visible or show a distinguishing part when several names end alike. **Steps** shows the full name. **All links** shows every distinct connection between nodes. **Main paths** hides a non-branch connection only when the same endpoints also connect through one or more intermediate steps. The inspector retains those dependencies.

When returning from **New run on default**, Back restores the position of the **Steps** list even if step details were closed. Keep keyboard focus visible when restoring the selected step on a short screen.

Drag the background to pan or focus the canvas and use the arrow keys. Use plus and minus to zoom and zero to fit. The zoom controls sit above the drawing area so they cannot cover a status. On screens up to 480 CSS pixels wide, a hint below 55% zoom suggests zooming in or using **Steps**. If fitting more than 12 steps would reduce the scale below 60%, the map opens at actual size, centered on a failed step, a waiting or running step, the selected step or the first step, in that order. **Fit graph** still shows the whole map. The percentage button returns to actual size and centers the selected step. **Find step** searches the current body, showing up to 50 matches with an exact match first. Press Enter to open the first result. Focusing a step at a scale below 60% brings it to actual size. The **Steps** view uses the same order, state and inspector. It opens by default at 760 CSS pixels or narrower. When resizing or rotating changes the drawing area, the graph refits. Otherwise it keeps the current pan and zoom. A visible focused step or detail control stays in view. Scrolling away to read events keeps your place. When resizing switches views, keyboard focus stays on the same step. After the version loads again, browser Back restores the previous run’s explicit **Graph** or **Steps** choice, map position, zoom and open or closed step panel. Kora brings the selected step into view. It uses this in-memory snapshot once and discards the restored view on an access recheck. Closing details returns focus to the step. Full screen is available where supported.

The [overlay](../web/src/stepEvidence.ts) uses events on the displayed page, up to 100 per read on consoles with the graph reader and 20 otherwise. It groups by instance ID, then requires one unambiguous path for that instance. Repeated instances at a path stay separate in **Recorded step instances**. Only a branch selection marks a chosen path. A skipped path also needs a recorded skip. **No event** means this page contains no matching evidence. Use **Earlier events** for an earlier observation. A run duration needs both start and settlement. A step duration needs matching start or claim and finish evidence for the same attempt.

Polling and paging update the states without reloading the version. A page change keeps the graph position, zoom and link setting but clears the event filter. The map is inactive until the new page arrives. A session recheck discards the map and cancels its read. A failed or inconsistent topology leaves authorized events and recorded instances available. If the catalog returns HTTP 404 with `API001`, the version may be an unpublished candidate. Use the recorded events. Other failures, including an unreadable 404 response, offer **Retry graph**. The notice includes safe request IDs when provided. A 401 ends the session. When graph services are absent the console makes no topology request. The [browser tests](../web/tests/browser/run-topology.ts) cover both navigation and mismatched evidence.

### Reading a known run

The step inspector follows new node events for the same active instance while the original event and matching attempt remain on the page. If a background update removes that evidence or changes the attempt, Kora closes the stale inspector and announces the change. Focus returns to the same node's **Inspect step** button if it is still available. The operator can then choose an attempt from the refreshed events.

Use **Cost and actions** or **Events** to move keyboard focus past a long report or list of steps. When the latest page identifies a pending review, the console places it before the step list. The approval control still requires a fresh question read.

After `kora open`, find the namespace on **Your session** and choose **Open run by ID** in its row. The namespace name still opens published graphs. Paste the exact run ID into the field for that namespace. Changing rows, changing pages or refreshing access discards the draft. Cancel or press Escape to return to the button.

Choose **Your session** from a run to reload the first page of access, including after a refusal. Back and Forward also recheck the destination. The server authorizes each event read independently. If a refreshed, complete session list excludes the namespace, the console clears the displayed history and inspector even when you cancel an event read. A partial page alone cannot establish that access was removed. The Account dialog on a run only shows access and session controls.

You can also open `/console/runs/{namespace}/{run_id}` directly or choose **Open run by ID** on another run in the same namespace. **Run history** shows the run ID, graph, version number and pinned version ID. Choose **Graph runs** to open the first page of Runs filtered to this graph in the same namespace, even from a direct link. **New run on default** opens the graph’s current default version and checks launch access again. **Inspect version** reads the pinned input schema, including for a retired release, without changing the default.

The [summary](../web/src/RunSummary.tsx) shows the newest `node.*` event per node instance on the displayed page, in event order. This is a partial history. For a queued step, the newest event for the same instance and non-null attempt ID can advance the display. An `attempt.claimed` event shows **Running** with **Attempt claimed**. An `attempt.retired` or `attempt.dispatcher_closed` event shows **Finishing** with **Attempt closing**. Only a matching attempt ID connects a node event to the named final step. The event inspector retains the original IDs and attempt history.

The time in a step row belongs to the node event or the newer attempt update shown in its place. A matching `attempt.recovery_required` shows **Recovery required**. An observation can describe live or stopped execution. **Execution observed** and **Execution state unknown** leave the current state unresolved. An attempt outcome describes only that attempt. An unrecognized attempt update displays its event name. Choose **Inspect step** to see the original node event and the available updates together.

Choose **Copy run ID** in the header or **Copy instance ID** in step details to copy the complete identifier. If clipboard access fails, select the text manually. In the compact event list, expand the information button for the exact timestamp, IDs and actor. Opening a step or attempt from an event on a graph-enabled console shows its details over the map. Escape returns focus to the event. Step rows, events and the inspector show the recorded step path when available. **Inspecting** marks the event open in the inspector. A branch step lists targets from the loaded `branch.selected` event for that node instance. Failures and cancellations show distinct public reasons without repeating the cancelled state. A completed step or attempt shows elapsed time only when the page contains matching start and end events. Queue and claim times are labeled when used as the starting point. No raw error text or cancellation notes appear.

**Show run inputs** opens a [parameter preview](interfaces.md#inspect-run-inputs) on demand. The browser checks the run ID and pinned graph identity against the event page before rendering inert JSON with exact numbers. Inputs identify the run and show indented JSON, as does the pinned schema. The truncation notice explains the 16 KiB and 32-level limits and recommends keeping a local copy for later comparisons. A 403 explains the transcript grant needed to view inputs and leaves history available. A denied transcript grant, a redacted artifact preview from this run or a dismissed 403 on inputs hides input shortcuts until access is rechecked. Closing the panel or rechecking access discards the parameters.

The event list identifies the latest or earlier page and when Kora observed it. Earlier pages also show this context above the summary and in the inspector. While the tab is visible, the latest page requests events again 2.5 seconds after each completed read until a run succeeds, fails or is cancelled. The same read updates an open attempt history. Hiding the tab cancels the poll. Earlier pages stay fixed. A failed read stops polling. If the connection breaks while loading events, choose **Retry page** to repeat the read. Automatic updates resume only on the latest page of an unfinished run. Retrying this read sends no run action. Ordinary reloads keep the previous summary and events visible with **Refreshing…**. A window focus check marks retained events as **Stale history** and clears saved output until access is revalidated. Rechecking access hides the review and its actions. If you interrupt a recheck while following an attempt, use **Reload latest** to refresh stale history.

Choose **Inspect step** beside an instance ID to see its events and distinct attempts on this page. When there are several attempts, choose one by its latest visible event, timestamp and ID. When several attempts appear on the page, each step event with a recorded attempt shows its ID. The attempt view lists that attempt’s events first. If the event that opened the inspector belongs to a different attempt or lacks an attempt ID, it appears separately below the list. **Follow this attempt** is available for active attempts. The attempt history also offers **Show attempt artifacts** when supported. **Return to inspected event** rechecks the original page. The inspector heading and close button stay visible while scrolling. Closing the inspector returns focus to the step and scrolls it into view.

The console requests the [saved result](../web/src/api/runResult.ts) automatically when the latest run-level event on the page is `run.succeeded`. The [scheduler](../src/kora/engine/run_settlement.py) records run settlement without a node or attempt ID. For a failed or cancelled run, the console explains that there is no saved result. When the page lacks a terminal run event, choose **Check for result** unless this visit has already shown a failure or cancellation for this run. A successful manual check or an `API002` conflict also refreshes the latest events. **Copy** copies the displayed JSON. Returning from **Graph runs** restores the **Run usage** disclosure after a new authorized result read.

The console checks the result against the run ID and pinned graph version in the displayed history. A mismatch shows `CLT003` and hides the output and usage. Later changes to the graph's default version do not affect this check.

The browser uses the same origin and session as the timeline at `GET /console/api/v1/namespaces/{ns}/runs/{run}/result`. The server checks current `transcripts` access before returning saved output. An in-progress [result conflict](interfaces.md#errors-and-read-projections) offers **Retry result**. Failed or cancelled runs direct the operator to inputs and available artifacts. A session page can omit a namespace because of pagination. An explicit denial suppresses the read. Missing results, denied access and interrupted reads leave permitted event history available. Changing runs, rechecking access and signing out discard the output and cancel pending reads. Returning to the page requires fresh authorization.

The feedback table pairs each topic's reported unique customer count with its source message IDs in the supplied order. It cannot verify customer identity from IDs alone. The table bounds rendering to 100 topics and 1,000 message IDs. Larger reports and other output shapes remain readable as JSON, including the single-step classifications. Run usage lists the reported model and billing class, coverage and known token counts separately from the final step. Unknown counts stay unknown.

### Inspecting costs

In **Inspect step**, select an attempt and choose **Show attempt cost**. The inspector shows that attempt's status, estimate, usage coverage and model reports, including for a failed attempt. It matches the attempt ID in the current run and checks the node instance ID when the event supplies one. A missing attempt has its own notice. An unknown price, a known subtotal and subscription usage remain distinct. Returning to an attempt requires a fresh read.

Choose **Show cost by attempt** on the run page, including for a failed run. The [cost section](../web/src/RunCost.tsx) reads the [whole run](interfaces.md#inspect-recorded-run-cost) independently of the displayed events and saved output. Compare the total with each step and its attempts. Read and observation times use the same local format as the event history. On the latest page, opening the run breakdown or choosing **Refresh cost** reads the retained reports and then reloads events with the breakdown open. **Reload latest** keeps the breakdown open. Earlier pages and attempt inspectors keep their selected history. Changing runs, rechecking access or signing out clears the breakdown. When any attempt is unsettled, a run total with model rows is labeled as an interim subtotal. When an attempt is unsettled and there are no model rows or missing reports, the console says no usage has been recorded yet. It shows a wait for startup only if all attempts in that total are created or claimed. Gap-free partial subscription usage explains why tokens have no USD estimate. **Oldest observation** identifies the earliest observation in the report. No transcript grant is needed to inspect cost.

A cancellation cause records a cancellation request. An unsettled attempt can still need cleanup, even on a cancelled run. Neither the run event nor the cost report certifies physical resource release. A missing report, an interrupted read and a denied read have separate recovery messages. Inbox and cost errors show validated codes and safe request IDs when available. An unreadable error body cannot override a 401 or 403. On an active history request, a 403 clears history as soon as the status arrives, while a refusal limited to Inbox leaves permitted history visible.

For a standard Inbox review, choose **Open run (new tab)** and then **Show run inputs** to check the original messages when available. The run checks your current access.

### Tracing published artifacts

On a run, choose **Show run artifacts**. While following the latest events, the open first page refreshes when a step or the run finishes. Multiple completions in one update trigger one read. Other pages, details and lineage stay in place. Use **Refresh** to check the first page immediately.

In the attempt inspector, **Show attempt artifacts** filters the same [published metadata](interfaces.md#inspect-artifacts-and-lineage) by attempt ID and by node instance when known. Even an empty filtered page can have a next page. The server advertises these readers with the `kora-artifacts` marker. Each read checks current access independently of the saved result.

The artifact list and **Producer** section show the producing step’s path when available, followed by its node instance ID. Open an output to check its producer, validation result, digest selection and the contract, artifact and payload SHA-256 digests. AgentSession artifacts have no inline preview. Empty upstream lineage points to **Show run inputs**. A redacted preview requires transcript access. An absent preview has no source. A truncated preview omits the content. A complete inline or derived preview can contain the literal JSON value `null`. The keyboard-scrollable JSON regions display inert text, escape directional controls and preserve numeric precision. The inspector offers no raw download.

Choose **Upstream** to find the inputs consumed by this version or **Downstream** to find outputs that consumed it. Follow a related artifact to its own producer, which can belong to another run in this namespace. **Back** rereads the previous selection and restores focus and scroll position when the row remains. The inspector remembers up to 16 steps. Escape closes the artifact view and returns to its opener.

If an artifact came from a different run, the detail and lineage views identify the producing run above the evidence and hide shortcuts for the original run. Choose **Open run** to inspect the producer's inputs, version and cost. Following an artifact alone keeps the original run open. An empty page describes only that page.

### Checking draft pull requests

Choose **Show external actions** to read [recorded outcomes](interfaces.md#inspect-external-actions), including after a restart. Pending dispatch means an approved request has no recorded outcome yet. An unknown outcome leaves creation uncertain. A refusal includes its reason. Created, observed and reconciled drafts show the approved commit and matching observed head. Reconciliation confirms a previously uncertain outcome. Only a verified GitHub link matching the PR number is available to open. Refreshing reads Kora's records without contacting GitHub.

### Cancelling a run

Once the timeline observes a run cancellation, **Check cleanup** reads the outstanding attempt count from the same preview endpoint. It takes focus if it replaces the focused **Preview cancellation** button while that button is in view. If you have scrolled away to read events, the update leaves you there. **Check cleanup** remains available during this visit even after later attempt events push the cancellation off the latest page. Refresh the count without submitting another cancellation. If the run finishes while a cancellable preview is open, the confirmation control disappears. A conflicting preview never offers a new cancellation from the cleanup view.

Choose **Preview cancellation** to review the whole run. The action disappears once the timeline observes a terminal run event. Check the exact number of unfinished nodes, new stop requests and outstanding attempts. The last count includes attempts already stopping. Review up to 50 affected IDs per page with step paths when present in the loaded events. **Confirm run cancellation** submits the displayed revision. If the run or an attempt changes after the preview, `API006` explains why the revision is stale. Choose **Preview again** and check the refreshed counts and IDs before confirming. If the dialog closes or the window rechecks access during submission, Kora warns that delivery is unknown. Open a fresh preview before acting again.

A cancellation request stops new work and closes waits. Completed work and published artifacts remain. **Cancellation requested** means attempts still need cleanup. Refresh the preview to check for zero outstanding attempts. **Close and refresh** or dismissing the receipt reloads the latest events. The timeline warns about pending cleanup only when it has evidence of an outstanding attempt. Zero outstanding attempts does not certify physical resource release. A refusal can reflect missing operator rights and leaves the signed-in session available.

The [run inspectors](../web/src/RunArtifacts.tsx) fetch only when opened. The inspection toolbar switches directly between version, inputs, available artifacts, external actions and cost. Rechecking access, leaving the run or signing out closes them and aborts pending requests. Reopen to check the latest state. The server checks the session and CSRF token when applying cancellation.

## Navigation and actions

| View | Primary question | Content and next action |
| --- | --- | --- |
| Graphs | What can our team run? | Namespace, graph, release and latest activity. Select a graph and inspect its required inputs |
| Graph | Where is work blocked? | Stable left-to-right layout, selected version and run. Open a node for inputs, checks, attempts, artifacts and spend |
| Runs | Which invocation matters? | Filter by graph, target, state and time. Show the initiator and graph service account separately. Keep the selection when returning from a run |
| Target | What has happened to this target? | Runs across releases for one target. Retain separate attempts and links to any external changes |
| [Inbox](#inbox) | Which runs need my input? | Open a pending request, inspect its context and respond |
| Cost | Where did the budget go? | Totals by run and attempt, failed branches, model, cache coverage and unknown amounts |
| System | Why is eligible work waiting? | Worker availability, limits, queue and recovery state at the permitted scope |

The console supports four actions. Start a run on the inspected default version using the graph's parameter form, answer an Inbox request, retry a failed node or cancel a run or node. Before retry or cancellation, preview affected nodes and attempts with exact counts and paged details. Show the selected retry strategy when applicable. The API rechecks permissions and state when applying the action.

A run URL identifies the namespace and run. Never put credentials or unbounded payloads into a link. Preserve the user's focus and scroll position when opening details. Keep the selected run stable when a newer one starts. An empty graph definition, no runs, no matching filter, inaccessible data and a connection error need different messages and recovery actions.

## Visual system

The [theme tokens](../web/src/index.css) define light and dark values for the [console](../web/src/console.css) and [graph](../web/src/runGraph.css). Use the same semantic token for a state in the catalog, run list, inspector and history. Icons come from the [shared set](../web/src/Icon.tsx). Each icon-only action has an accessible name. A node’s icon identifies its type. Its separate status line describes the evidence.

| Element | Treatment |
| --- | --- |
| Page and panels | Use `--canvas` for reading surfaces, `--surface` for secondary rows, and `--plane` with `--grid` for the map. Separate sections with `--line` and dense rows with `--faint`. |
| Type | Use 26/34 px for the main title, 14/20 px for body text and 12/16 px for IDs. Use tabular figures for timestamps and measurements. Reveal long names in step details. |
| Spacing | Group related controls with 4–8 px gaps. Allow 12–20 px inside cards and tables. The desktop gutter scales from 20 to 56 px and narrows to 16 px on phones. |
| Interaction | Use `--accent` for primary actions and navigation, `--selected` for the current row, `--focus` for the keyboard outline. Keep destructive choices distinct from navigation. |
| Graph | Use 196 × 96 px cards at actual size. Keep the inspector alongside the graph above 1000 px and below it on narrower screens. Give the selected step a ring even when it also has a failure border. |
| Density | Keep status, step path and cause in the first reading order. Leave IDs, raw JSON, schema, usage, costs and lineage available on demand. |

## State and motion

| Meaning | Color and shape | What the reader needs |
| --- | --- | --- |
| Not started or inactive | Gray dash, skip or cancellation symbol | Why there is no active attempt |
| Running or waiting on a system | Blue dot | Active step, queue reason, backoff or deadline |
| Waiting for a person | Amber ring | Requested input, deadline and link to the Inbox item |
| Succeeded | Green check | Result, evidence and next step |
| Failed | Red cross | Cause and available recovery action |

The [state labels](../web/src/RunState.tsx) use an amber ring for a review question. In history, this requires a matching `approval.requested` after the latest `node.waiting` for the same instance, with no later approval event closing or replacing the request. A wait without that evidence has a blue dot and an unknown reason. A gray diamond marks an unknown state alongside its original event name. Only the latest page with one such wait can offer **Review in Inbox**, subject to current access and a fresh question read. For several waits, choose the question from Inbox. The shortcut checks the v1 question by node ID. The event page does not identify a bound approval or expose its separate question ID.

Always pair color with a shape and a state word. Preserve the underlying reason. A cancelled run can still have work awaiting cleanup. Show it. Keep node locations steady while events arrive. Avoid blinking indicators, layout jumps and animations that suggest progress when a worker is waiting.

Use IBM Plex Sans for interface facts, Mono for commands, IDs and revisions, and Serif for model prose. Retain a textual distinction between evidence and narrative even when fonts fail. Support light and dark appearances, keyboard navigation, visible focus and readable contrast. Keyboard focus scrolls controls clear of the viewport edges so their outlines stay visible. Consult the [stylesheet](../web/src/index.css) for active tokens and the [browser suite](../web/tests/browser/) for current behavior.

**Status** and **Per page** use native selection menus that grow with the text and keep the full option and arrow visible. The status filter is at least 44 CSS pixels tall. The artifact page size menu is at least 40 CSS pixels tall, increasing to 44 on narrow screens.

Distinguish a cancellation request from confirmed resource release. Mark stale data while reconnecting. Distinguish access loss, a failed read and a missing artifact.

## Inbox

The Inbox lists pending `human_input` requests the signed-in person may see. Each item shows the question, graph, run, step and time remaining. Opening it from the queue or the waiting node shows the same request. An authorized person can answer, choose an option, provide missing data or approve or reject an action with feedback.

For approvals, show the proposed action, saved result, measurements, costs and missing evidence before the agent's explanation. For code changes, show the commit and link to its exact diff on the code host. Show failed alternatives alongside the selected one. In the SQL example, the reviewer can see the 13 missing rows even though the selected patch passed.

If the result or evidence changes, mark the request stale and require a [matching approval](trust.md#approving-the-actual-result). Keep the earlier decision attached to the original inputs.

## Operator scenarios

- Using the console alone, explain which checks passed, where a run waited and why a decision became stale when the result changed.
- Use public operations to inspect a stopped run, identify its last confirmed result and check the status of any external action.

For the Git integration, verify the displayed revision and protected checks, show why a later push invalidated approval, and check the draft PR status.
