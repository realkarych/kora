# Personal maintenance graphs

These graphs can spend model quota and publish live GitHub changes. Use a trusted Personal installation. Review the static settings in each graph before deploying. Compilation, offline preflight and deployment create no schedules.

## Start with one run

| Goal | Start here | What one run can produce |
| --- | --- | --- |
| Remove code that no caller needs | [dead_code](dead_code/graph.py) scans the repository. Use `path` or `focus` to narrow the search. | One draft with a tested removal, or an explanation of why the graph stopped. |
| Strengthen one part of the project | [component_hardening](component_hardening/graph.py) picks the next entry in `rotation`. Replace the example paths with your own. | One draft for the selected component, or an explanation. |
| Turn recordings into proposals | [video_ideas](video_ideas/graph.py) reads local channel folders. Supply `channels` and optionally `author_context`. | Up to three issues with examples, checks and references to the recordings. An empty selection is valid. |

To see the steps without running a model or setting up a service, start in the repository root and compile a graph locally.

```sh
kora compile infra/graphs/dead_code/graph.py --format json | jq '.graph.nodes | keys'
```

In either coding graph, read `audit`, `refute`, `edit`, `verify`, `review` and `publish` in order. The other steps handle decisions and explain early exits. If you change the search prompt, keep the independent check on the original code and the final review on the edited tree.

## Configure the service

Use the same Personal directory in the service and client shells. For a standard local installation, leave `KORA_URL`, `KORA_TOKEN`, `KORA_CA_BUNDLE` and `KORA_MCP_TOKEN` unset and select the directory explicitly. Replace the path if you started Personal elsewhere.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
```

Configure only what your chosen graph needs.

- For [dead code](dead_code/graph.py) and [component hardening](component_hardening/graph.py), register the repository as `project`. Allow the live ref `master` and a trusted `verify_change` command. Both examples give the tests 20 minutes. For example, set `KORA_REPOSITORIES` to `{"project":{"path":"/absolute/path/to/repo","refs":["master"],"commands":{"verify_change":{"argv":["uv","run","--offline","--locked","pytest"],"max_timeout_seconds":1200}}}}`. Keep local master current or configure the registered upstream. Edit the component IDs and paths to match your project.
- If you already use the earlier `suite` profile, keep its original command and timeout. Add `verify_change` alongside it. Kora checks the original command profile when you read saved results. Changing or removing it can make them unreadable.
- Configure [Personal publisher bindings](../../docs/src/content/docs/extensions.md) in the private file named by `KORA_PERSONAL_PUBLISHERS`. Use `github:reviews` with the matching base branch for drafts. For [video ideas](video_ideas/graph.py) use `github_issue:tracker` with existing labels `type:enhancement` and `type:design`. Both destinations send receipts to the Personal Inbox. Neither example requests a GitHub mention. Grant direct publishing only to the service. Keep credentials out of agent inputs and use a dedicated account with no publishing tools in the reader's profile.
- Set `KORA_MEDIA_ROOT` to an absolute directory outside Git. Have a trusted local feed place complete videos in a subdirectory per channel, such as `talks/123.mp4`. Use immutable unique filenames. Kora scans those folders each run. It does not download videos. Put trusted `ffprobe` and `ffmpeg` binaries on the service PATH. The graph uses `MediaMode.FRAMES` with up to four timestamped images and no audio. Check the image hashes in the attempt trace. Keep the reader separate from GitHub publishing credentials.
- Restart the service after changing settings. Run `kora preflight infra/graphs/video_ideas/graph.py --json` and repeat for the graphs you intend to use. Resolve missing capabilities before deploying. Local checks do not verify remote access.

## Run a code search once

After configuring the service, check the installation and deploy the version you want to run. The shell examples use `jq` to read JSON.

```sh
kora preflight infra/graphs/dead_code/graph.py --json
version=$(kora deploy infra/graphs/dead_code/graph.py --json | jq -er '.graph_version_id')
```

The next command starts a live search and can open a draft. Choose a fresh key for each new run. If the response is lost, repeat the same command with the same key, inputs and version.

```sh
kora trigger dead_code --graph-version "$version" --idempotency-key cleanup-001 --json
```

Copy the returned `run_id` into `kora open RUN_ID`. Select a step, inspect its attempt and open the trace. From a terminal, use `kora events RUN_ID --json` for progress, `kora result RUN_ID --json` after success and `kora actions RUN_ID --json` to check for a draft or issue. A successful run can stop at a decision without publishing anything.

## Deploy and schedule video analysis

Run these commands on the service host with its `KORA_STATE_DIR`. Review [checked.py](video_ideas/checked.py) first. It runs with the service account’s permissions. Compare the installation digest with the pin in [the graph](video_ideas/graph.py). Install the module for each deployed version before starting a run or setting a schedule.

```sh
version=$(kora deploy infra/graphs/video_ideas/graph.py --json | jq -er '.graph_version_id')
kora extensions install "$version" checked infra/graphs/video_ideas/checked.py --json
```

To try one live batch, use `kora trigger video_ideas --graph-version "$version" --param 'channels=["talks"]' --json`. This can create issues and mark videos as seen.

The next command registers a recurring schedule that can create issues. Choose your channel names, cron and timezone before running it.

```sh
kora schedule set video_ideas --graph-version "$version" \
  --cron '0 9 * * MON,THU' --timezone Europe/Moscow \
  --param 'channels=["talks","demos"]' --json
```

The graph selects up to ten unseen paths in sorted order. It allows up to two concurrent reads. The built-in Personal worker runs one at a time. Both the frame reader and the curator use `Codex(tools=False)`. To use Pi, import `Pi` from `kora.harness` and specify a model available to your subscription, for example `Pi(model="gpt-6.2-sol", tools=False)`. The curator runs once when there are observations. It uses the supplied observations and optional `author_context` to combine related proposals and discard known work. It can return up to three ideas.

To supply context, pass a second parameter like `--param 'author_context={"project":"A local task runner","ideas":[{"idea":"Show elapsed time","status":"resolved","source":"release notes"}]}'`. Describe your project in up to 800 characters. Supply up to eight entries with status `existing`, `resolved` or `rejected`. Each `idea` and optional `source` can contain up to 160 characters. Use only information you can share with the model. Neither model step queries GitHub.

The checker resolves each citation against the successful reads. For example, `2.1` means the first observation from the second successful read. The checker uses the original batch positions to attach the relative filenames and the cited observations to the issue. Review the proposed content and the frame times yourself. The checker validates references and time syntax. Model judgments about the images can be wrong.

An invalid citation stops the batch before publication. With `commit_on="run_success"`, a successful run marks every successfully read path, including those with no ideas. Failed reads stay eligible. If every read fails, or if selection, checking or publication fails, the run leaves the paths eligible for another attempt. Check `kora state show video_ideas --json` and inspect prior deliveries before retrying. A failed run can already have created an issue. Kora keeps the first proposal for each key in a batch and checks existing issues by key before publishing. A new model response can assign a different key to the same idea.

## Scope a code search

For a coding graph, deploy its file and use the matching graph name and version. Both graphs accept optional string parameters `path` and `focus`, each up to 1,024 characters. Unknown fields, wrong types and overlong values fail at start. Omit the fields or supply empty strings to scan the repository or the selected component. A one-off run with `--rotation-target` preserves the next automatic target. Inspect it with `kora rotation show component_hardening --json`.

This example starts a live run that can open a draft. Set `code_version` to the deployed version of `component_hardening`.

```sh
kora trigger component_hardening --graph-version "$code_version" \
  --rotation-target cli --param 'path="src/kora/cli"' \
  --param 'focus="Check repeated option parsing"' --json
```

Both coding graphs pass the run parameters as `scope` to `audit`, `refute`, `edit` and `review`. The prompts ask each agent to honor user filters. In `component_hardening`, they restrict production edits to the selected rotation target and allow related tests in the usual test directory. These instructions do not enforce file access or patch boundaries. Check the diff independently before merging a draft. The `verify_change` command can enforce fixed path restrictions on the changed tree. It receives no run parameters. Checking the selected target in that command requires a separate trusted source for the target.

`audit` proposes one change and `refute` checks it against the unchanged tree. Both must name the retained coverage for a proposed test removal. After an approved edit, `review` checks the changed tree against the proposal, the independent evidence and the suite’s `passed` flag. Publication requires a passing suite and approval from `review`. The publisher checks the full report against the proposed change. A clean audit produces no draft. An unapproved edit skips `verify`, `review` and publication and returns a `no_change` note.

Both coding graphs set `dedup_key="inputs.change.patch_sha256"`. Within the same namespace, graph and destination, Kora reuses a confirmed open draft for a byte-identical verified patch even if the finding or evidence changes. Any difference in the Git diff bytes produces a distinct key. A new base commit changes the key only if it changes the diff. Earlier drafts with different, manually chosen keys stay separate, so the first run after upgrading can open another draft for the same fix.

## Measure proposal quality

For code, use Run Review with `expected="confirm"`. The assessment reads `refute.verdict` on the original tree. A confirmed finding scores `pass` even if a later edit is declined. A disputed finding scores `fail` even if the run correctly withheld the patch. An audit with no proposal gives `incomplete`. To measure the confirmation rate, divide confirmations by the total number of confirmed and disputed proposals. Report runs without a proposal and failures separately. The benchmark’s overall score includes incomplete cases. Compare the same revision, target and filters, and check disputed cases by hand. An independent agent can misjudge a finding.

For video, use `expected="pass"`. A passing `checked` result means the checker accepted the proposals and their references. If there are no inputs, observations or proposals, the graph skips `checked` and Run Review reports `incomplete`. Inspect the actual issues to judge usefulness and duplication. The [saved run assessment](../../docs/src/content/docs/compare.md#assess-a-saved-run) needs no extra model call with `judge=false`.
