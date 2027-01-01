---
title: "Edit and test a trusted Git project"
description: "Run Claude Code, Codex or Pi on a pinned Git commit, attach screenshots and skills, run checks and inspect a local patch."
sidebar:
  label: "Trusted Git projects"
---

[Where is my patch?](#patch) For a diagnosis from a log alone, [skip Git registration](./ci-tutorial.md).

The same `node.agent` can edit files, run commands and use the web on macOS or Linux or a [local Team worker](./team-setup.md). Each attempt starts in a private empty directory by default. Supply `repo` and `rev` to start from a Git commit and save a patch.

:::caution
**Use only code and inputs you trust.** Agents, project scripts and tools run with the worker user's permissions without interactive approval. Git worktrees share repository metadata and cannot isolate files, credentials or network access. Review the graph, exact commit and sources of input before granting access.
:::

## Register a Team project

Set `KORA_TEAM_REPOSITORIES` on both `kora serve-team` and `kora worker --runtime local`. Each process falls back to `KORA_REPOSITORIES` when the Team variable is unset. For example, use these JSON values for the same project on the two hosts.

| Process | Value |
| --- | --- |
| Server | `{"app":{"rev":"0123456789abcdef0123456789abcdef01234567","mcp":false}}` |
| Worker | `{"app":{"path":"/srv/app","rev":"0123456789abcdef0123456789abcdef01234567","mcp":false}}` |

Replace the example revision with the full commit ID on both hosts and in the graph. Only the worker needs the checkout and permission to create Git worktrees. In Compose, pass the two values through service-specific overrides and mount the project on the worker. Restart both services after changing pins.

To keep two revisions available together, register two JSON keys, such as `rates_current` and `rates_trial`. Give each its own full `rev` and MCP setting on both hosts. Both worker entries can point to the same trusted `path`. Each graph must pair its `repo` with the matching `rev`. Personal accepts the same aliases in its JSON mapping.

To enable native MCP, set `"mcp":true` on both sides and `mcp=True` on the agent. Review the worker's private `mcp.toml` (Codex) or `mcp.json` (Claude Code or Pi) in `KORA_WORKER_AGENT_DIR`. A Claude Code attempt with MCP enabled requires this file. The worker copies it to a fresh profile and accepts only servers from that configuration. The token used to operate Kora through MCP stays with the external client.

## <span id="register-a-personal-project"></span>How to connect a project in Personal

[Install and sign in](./install.md) with a compatible Claude Code, Codex or Pi CLI. Put build and test tools on `PATH` before starting Kora.

For a trusted checkout, set `export KORA_REPOSITORIES="$PWD"` at its root before setup. Separate multiple paths with `:` or `,`. Kora uses the directory name as the project, pins HEAD at service startup and puts worktrees in `$KORA_STATE_DIR/worktrees/<project>`. This form leaves MCP off. Use JSON as shown below to choose an alias, a different commit or MCP access.

Choose a unique project name of 1–64 ASCII letters, digits, dots, underscores or hyphens. Start with a letter or digit. The name `local` is reserved. If the checkout directory is named `Invoice Tools`, skip the simple path setup and use the JSON example below. Keep the space in `path`, use `app` as the key and set `repo="app"` in the graph. You can leave the directory name unchanged.

For simple paths, run this in the checkout. Use the printed directory name instead of `app` for `repo` and the full commit for `rev`. Skip the JSON assignment below. Stop the previous service and run `kora setup`. Personal keeps worktrees and patches under `$KORA_STATE_DIR/worktrees`. To override the root, set `KORA_WORKTREES_DIR` to an absolute path owned by you without group or other write access.

```sh
project="$(git rev-parse --show-toplevel)" &&
  cd "$project" &&
  export KORA_REPOSITORIES="$project" &&
  basename "$project" &&
  git rev-parse HEAD
```

Run the following from the root of your trusted Git checkout with a working `/usr/bin/git` and Python 3. Leave `KORA_URL` and `KORA_TOKEN` unset. This example uses a separate personal state directory. If a service already uses that directory, stop it with `kora down` with the same `KORA_STATE_DIR` before changing settings. For Claude Code or Pi, replace `kora up --port 0` with `kora up --claude --port 0` or `kora up --pi --port 0`.

For both registration formats, keep the worktree root outside the source checkout. Use real directories without symlinks. Kora checks the paths at startup and creates missing directories when the step starts.

```sh
project=$(git rev-parse --show-toplevel)
rev=$(git rev-parse --verify 'HEAD^{commit}')
export KORA_REPOSITORIES=$(python3 -c '
import json, sys
from pathlib import Path
print(json.dumps({"app": {"path": str(Path(sys.argv[1]).resolve()), "rev": sys.argv[2]}}))
' "$project" "$rev")
export KORA_STATE_DIR="$HOME/.local/share/kora/coding"
kora up --port 0
printf '%s\n' "$rev"
```

The service reads this local mapping at startup. The graph refers to `app` and the full commit ID. Kora excludes uncommitted files from the new checkout. A new revision needs an updated mapping, a service restart and a matching graph release. If `KORA_REPOSITORIES` is unset, the service reads the old `KORA_PERSONAL_CODING` variable.

## Write a coding step

Save this as `graph.py`. Substitute the registered commit. Use `harness=Harness.CLAUDE` for Claude Code or `harness=Harness.PI` for Pi. Personal can mix clients in a graph.

```python
from pydantic import BaseModel

from kora import Graph
from kora.graph import PARAMS, Input, Runtime, node
from kora.harness import Harness


class Summary(BaseModel):
    report: str


@Graph(namespace="default", runtime=Runtime.LOCAL)
def verify_change() -> None:
    _check = node.agent(
        "check",
        harness=Harness.CODEX,
        repo="app",
        rev="0123456789abcdef0123456789abcdef01234567",
        prompt="""Read the project instructions. Find and run the relevant tests.
Fix one failing test by correcting the implementation. Do not change tests.
Run the tests again and build the project. Do not commit or push.
Report the commands, any failures and what changed.""",
        inputs=[Input("data", PARAMS)],
        output_schema=Summary,
    )
```

Leave out `trust_repo_config` for this step, even when using Claude Code. The shared `node.agent` signature also covers graphs that declare a `VcsRef` output. Only those agents require `trust_repo_config=False`.

The graph can pass the resulting JSON to other nodes. Each coding attempt, including a retry, starts from the pinned revision in a separate worktree. To include edits from an earlier step, pass its change explicitly. Allow retries only if repeating the commands and network requests is safe.

Personal automatically records attempt traces for Git agents, both at a pinned revision and when a step receives an earlier change through `workspace=step.change`. The local Team HTTPS worker also supports Git traces. For a successful or failed attempt, run `kora trace run_ID --attempt att_ID` and check the [trace outline](./runs.md). Add `--view prompt` for the prepared request, `--view turns` for recorded messages and tool activity, or `--view raw_output` for the answer before validation. These views can contain project text. Keep them private.

## Add screenshots, skills and MCP tools

Set the fields you need directly on `node.agent(...)`. The [repair example](https://github.com/realkarych/kora/blob/master/examples/local-coding/README.md) combines an image, a skill, unit tests and a web request.

```python
repo="app",
rev="0123456789abcdef0123456789abcdef01234567",
images=["design/form.png"],
skills=[".agents/skills/frontend/SKILL.md"],
mcp=True,
```

- **Images.** Choose up to four committed PNG, JPEG or WebP files, at most 1 MiB combined. Each side is limited to 8,192 pixels and the area to 16,777,216 pixels. Kora supplies the images directly to the client.
- **Skills.** Choose up to 16 committed UTF-8 files named `SKILL.md`, at most 256 KiB combined. Name the skill in the prompt and specify the expected checks. Use relative paths inside this commit for both lists. Symlinks and parent paths are rejected.
- **Web.** Claude Code and Codex support native web search. All three clients can run network tools such as `curl`. Pi can also use a configured search server. This mode has no domain filter.
- **MCP.** For Team, use the project permissions above. In Personal, add `"mcp": True` to the Python project mapping above, restart the service and set `mcp=True` in `node.agent(...)`. Review each server before enabling it. Shell commands can still call external programs when MCP is off.
  - Claude Code loads servers only from `~/.claude/mcp.json`. When a project allows MCP, Kora checks this file at startup for the primary Claude client and before each Claude step that requests MCP. Use a regular file you own with no other hard links. Both `0600` and `0644` work. Protect secrets with `0600`. See [`claude_mcp`](./troubleshoot.md) for startup failures.
  - For Codex, keep all settings for an enabled server in your user `config.toml`. Codex must report `user` as the source of the server’s `command` or `url`. Kora disables the server for the run if **any** of its settings come from the project or a `-c` flag (`sessionFlags`), even if you override only `enabled`. Codex needs no separate `mcp.json`.
  - Pi uses your `~/.pi/agent/mcp.json` if present. Both `0600` and `0644` work. Check that it is a regular file you own and run `chmod 600 ~/.pi/agent/mcp.json` if needed.

In Personal, `mcp=True` permits native MCP for a registered project. The field takes a boolean. Configure the server list in the selected client. The `personal_unverified` preflight status means Kora did not check the worker. A server can appear in a global list while its tools are unavailable in the agent’s session. Check that the session lists the tool and that a read returns the expected data. Separately, [`kora mcp`](./integrations.md) lets external clients operate Kora.

## Run and review

Before starting, check `kora preflight graph.py --json` and the pinned commit. The agent can send project data to the model, run commands and use the worker’s network access and model quota. In Personal, publishing a new version makes it the default even if the run fails.

On Team, have an Editor publish the graph and an Admin enable its account. An Operator can run `kora trigger verify_change --graph-version gv_ID --json` with the published ID. The [Console](./console.md), MCP, schedules and signed webhooks can also start runs. The worker keeps the worktree and the original patch.

In Personal, `kora run` starts the version it deploys.

```sh
kora run graph.py --timeout 600 --json
```

Save the run and attempt IDs. A CLI wait timeout leaves the run active. Follow it with `kora events run_ID --json` and `kora result run_ID --wait --json`. Each coding attempt has up to 15 minutes, subject to shorter workflow and lease deadlines.

### <span id="find-the-patch"></span><span id="patch"></span>Where is my patch?

In the [original profile](./settings.md), run `kora events run_ID` and match the coding step to its successful `att_` ID. A free-text report can say `BLOCKED` and still satisfy its schema. Check the tool response and test the patch on the pinned revision.

The agent's JSON appears in `kora result`. The patch has its own file outside `kora artifacts`. For the single step above, take `attempt_id` from `kora result run_ID --json`. With retries or several steps, use the coding attempt from events.

#### <span id="team-patches"></span>Get a Team patch

On `master` after v0.1.3, open **Git patches** in the Team run or list patches with the first command below. A Viewer can see the step, attempt, base commit, size and SHA-256. **No changes** means the file is empty. A successful step can have a patch even if a later step failed.

If the [server kept a copy](./team-setup.md#patch-storage) and you also have **Transcripts**, choose **Download patch** or use the second command. Replace both IDs and choose a new filename in a private directory.

```sh
kora patches run_ID --namespace default
kora patches run_ID --namespace default --attempt att_ID --output review.patch
```

The CLI verifies the size and SHA-256, then creates the file with mode `0600`. It never overwrites a file or applies the patch. **Worker only** means you need the original file. **Expired** means the server copy is no longer available. If an older worker reported no patch details, check the worker directly.

#### Check the original file

For Team, ask the worker operator to run the checks below with `root="$HOME/src/worktrees"` in place of the Personal assignment.

Replace `att_ID` below. Run these checks from the original project root with the same environment as setup. The directory name comes from the checkout even if you registered an alias. The checks leave the checkout unchanged.

```sh
attempt=att_ID
project=$(git rev-parse --show-toplevel)
root="${KORA_WORKTREES_DIR:-${KORA_STATE_DIR:-$HOME/.local/share/kora/personal}/worktrees}"
worktree="$root/$(basename "$project")/kora-${attempt#att_}"
printf 'Patch: %s\n' "$worktree.patch"
git -C "$worktree" status --short
if test ! -f "$worktree.patch"; then
  printf 'Patch file missing. Check the attempt and worktree root.\n'
elif test -s "$worktree.patch"; then
  git apply --stat "$worktree.patch"
  git apply --check "$worktree.patch"
else
  printf 'Empty patch. No changes.\n'
fi
```

`git apply --check` tests whether the patch fits the current files. It can pass on a different commit. For a handoff, use the [offline checker in the Kora source tree](https://github.com/realkarych/kora/tree/master/examples/local-coding#verify-a-private-patch-offline) and a matching Python environment. On `master` after v0.1.3, `inspect` checks a separate clone’s `HEAD` against the full revision in the graph and prints the patch SHA-256 and resulting tree ID. The recipient runs `verify` on their own copy with the expected digest. Compare the project, attempt, revision and tree ID over a trusted channel. Share only the authorized patch. Keep the worktree and service profile on the worker.

A successful step saves a private patch up to 8 MiB, including new non-ignored files. An empty file means there is no diff. Review the patch and repeat the checks independently. Kora validates the JSON answer. A successful answer alone does not prove the tests passed. After failure or cancellation a partial worktree may remain. Kora keeps worktrees and branches for inspection and does not automatically apply, push or open a pull request.

In Personal, stop the service when finished. This preserves run history. Remove reviewed worktrees with `git worktree remove "$worktree"` after saving your edits. Git refuses to remove a dirty worktree by default.

## Follow live Git refs, hand off changes and run trusted checks

To follow an allowlisted branch or `HEAD` without restarting Kora or republishing the graph, add `"refs"` (and optional `"upstream": true` for a Kora-managed bare mirror under `$KORA_STATE_DIR/mirrors/`) to the repository JSON entry. Simple path registration (`KORA_REPOSITORIES="$PWD"`) also allows `rev="HEAD"`. Kora resolves the ref once per run and pins that exact full commit SHA across retries, downstream steps and verification. If the ref or upstream source is unavailable, the run fails visibly without falling back to a stale checkout.

To pass an agent's verified edit to downstream agents or checks, declare `outputs=[StructuredOutput("summary"), VcsRef("change")]` on the coding `node.agent(...)`. Downstream nodes select `workspace=step.change` and `inputs=[Input("change", step.change)]` so each step receives its own isolated worktree at that verified change. Empty patches are recorded explicitly.

To run an operator-authorized test command on a checkout or change with a bounded timeout up to 1,800 seconds and automatic lease renewal, register named command profiles via `KORA_COMMANDS` (or `KORA_TEAM_COMMANDS` on Team) or `"commands"` in the repository JSON (Personal also permits static literal `cmd=[...]` when `"commands": true` is set on the project).

Keep the original profile while it remains trusted and you need to read past results. Kora checks the profile name, every argument in `argv` and `max_timeout_seconds` again when it reads a saved command report. Changing a path or even raising the limit in place can make `kora result run_ID` return `API011` for a successful run. For example, keep `suite` and register `suite_v2` for the new command. Use `profile="suite_v2"` in the next graph version. Reading an old result does not run the command again.

To clean up finished Kora worktrees, branches and patches safely without touching active runs, open waits or user worktrees, run:

```sh
kora worktrees prune --dry-run --json
kora worktrees prune --json
```

```sh
kora down
unset KORA_REPOSITORIES KORA_STATE_DIR
```

## Run Personal Codex without Git

Omit `repo` and `rev` for a private scratch directory. Scratch images and media use relative paths under `KORA_MEDIA_ROOT`. Skills use `KORA_SKILLS_ROOT` (default `~/.codex/skills`). Existing graphs that specify only `media` keep their attachment behavior. A skill supplies instructions. Use `required_mcp` only for actual standalone MCP servers.

Personal Codex turns off built-in apps with `features.apps=false` when MCP is off. To disable another feature, pass a literal list such as `Codex(disabled_features=["plugins"])`. Team and evaluation profiles remain fixed. Preflight checks local configuration without contacting servers. Check tool availability in the actual session before relying on it.

A scratch directory still gives the model access to tools by default. To work only with the data you supply, use `Codex(tools=False)` or `Pi(model=GPT_5_4, tools=False)`. See the [two-step example](./nodes.md#run-a-step-without-tools) for the settings Kora checks and the limits of Pi’s reporting.

## Inspect a local video

Set `KORA_MEDIA_ROOT` to an absolute directory outside Git and restart Personal. Import `MediaMode` from `kora.graph`. On a scratch `node.agent` select one file with `media=["talks/demo.mp4"]` or use `media=["inputs.item.file"]` with an input named `item`. Omit `images`, `skills` and `required_mcp`. Treat everything visible in the recording as untrusted.

- For a comparison across Codex, Pi and Claude Code, set `media_mode=MediaMode.FRAMES` and leave MCP off. Put trusted `ffmpeg` and `ffprobe` on the service PATH. Kora reads MP4, MOV, WebM or MKV locally and sends up to four JPEGs, each at most 1280 × 720 or 720 × 1280, within 1 MiB total. The model receives the selected images without the video or its absolute path. Audio is not inspected. On Personal Codex and Pi, `MediaMode.FRAMES` also supports `tools=False` (with an explicit unprefixed `model` on Pi).
- In Personal Codex, `media_mode=MediaMode.NATIVE`, `media_provider="video-understanding"` and `mcp=True` authorize the Video Understanding app to receive the entire MP4 or WebM, including any audio track. Native mode requires tools enabled and rejects `tools=False`. The app must already be authorized in the profile and its tools must return images with timecodes. Kora requests frames only. Use a profile without unrelated MCP servers starting automatically.

**Codex 0.180.0 cannot inspect local video through Kora’s direct RPC.** The app lists `path` in `openai/fileParams`, but `mcpServer/tool/call` passes a path string to a connector that expects a file object. A direct test of `get_metadata` returned `INVALID_ARGUMENT`. Kora detects this limitation in the tool declaration and stops before sending the path, invoking either tool or starting the model. To use local frames, select `MediaMode.FRAMES` explicitly.

Run preflight before deploying. Kora never installs decoders, enables a provider or changes modes for you. Missing tools, invalid media or unconfirmed delivery fail the attempt. Compare the mode, timestamps and SHA-256 of each image in the attempt trace. Keep the source file and decoder versions fixed for a repeatable comparison.
