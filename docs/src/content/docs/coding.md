---
title: "Edit and test a trusted Git project"
description: "Run Codex or Pi on a pinned Git commit, attach screenshots and skills, run checks and inspect a local patch."
sidebar:
  label: "Coding on a Mac"
---

On an Apple silicon Mac you can give a single `node.agent` a working copy of your project. It can read files and images, edit code, use tools, run shell commands and access the web. A step without `coding` stays text-only, even when another step has these permissions.

:::caution
**Only use code and inputs you trust.** The agent, project scripts and tools run on your Mac without interactive approval. A Git worktree shares repository metadata and does not isolate your account, other files, credentials or network. Treat instructions in web pages and images as untrusted. Review the graph and the exact commit before starting. Keep private material out of the checkout and prompts.
:::

## Register a project

[Install and sign in](./install.md) with Codex `0.179.0` or Pi `1.10.0`. Run `kora install-agent codex` again if you installed Codex before coding support. It also installs and verifies `codex-code-mode-host` beside the client. Put test and build tools on your `PATH` before starting Kora.

Run the following from the root of your trusted Git checkout with a working `/usr/bin/git` and Python 3. Leave `KORA_URL` and `KORA_TOKEN` unset. This example uses a separate personal state directory. If a service already uses that directory, stop it with `kora down` with the same `KORA_STATE_DIR` before changing settings. For Pi, replace `kora up --port 0` with `kora up --pi --port 0`.

Use real directories for the checkout and `~/src/worktrees/<checkout-name>`. Symlinks in either path and worktree locations inside the source checkout prevent startup. Kora creates missing worktree directories when the step starts.

```sh
project=$(git rev-parse --show-toplevel)
rev=$(git rev-parse --verify 'HEAD^{commit}')
export KORA_PERSONAL_CODING=$(python3 -c '
import json, sys
from pathlib import Path
print(json.dumps({"app": {"path": str(Path(sys.argv[1]).resolve()), "rev": sys.argv[2]}}))
' "$project" "$rev")
export KORA_STATE_DIR="$HOME/.local/share/kora/coding"
kora up --port 0
printf '%s\n' "$rev"
```

The service reads this local mapping at startup. The graph refers to `app` and the full commit ID. Kora excludes uncommitted files from the new checkout. A new revision needs an updated mapping, a service restart and a matching graph release.

## Write a coding step

Save this as `graph.py`. Replace the example commit with the value printed above and adapt the prompt to your project. For Pi, use `harness="pi"`. All agents in a graph must use the same client.

```python
from kora.artifacts import StructuredOutput

from kora import graph, node


@graph(namespace="default", runtime="local", params={"type": "object"})
def verify_change() -> None:
    _check = node.agent(
        "check",
        harness="codex",
        coding={
            "repo": "app",
            "rev": "0123456789abcdef0123456789abcdef01234567",
        },
        prompt="""Read the project instructions. Find and run the relevant tests.
Fix one failing test by correcting the implementation. Do not change tests.
Run the tests again and build the project. Do not commit or push.
Report the commands, any failures and what changed.""",
        inputs={"data": "$params"},
        output={"summary": StructuredOutput},
        output_schema={
            "type": "object",
            "properties": {"report": {"type": "string"}},
            "required": ["report"],
            "additionalProperties": False,
        },
    )
```

The graph can pass the resulting JSON to other nodes. Each coding attempt, including a retry, starts from the pinned revision in a separate worktree. Changes from another step do not carry over. Allow retries only if repeating the commands and network requests is safe.

## Add screenshots, skills and MCP tools

Replace the `coding` argument above with the fields you need. The [repair example](https://github.com/realkarych/kora/blob/master/examples/local-coding/README.md) combines an image, a skill, unit tests and a web request.

```python
coding={
    "repo": "app",
    "rev": "0123456789abcdef0123456789abcdef01234567",
    "images": ["design/form.png"],
    "skills": [".agents/skills/frontend/SKILL.md"],
    "mcp": True,
}
```

- **Images.** Choose up to four committed PNG, JPEG or WebP files, at most 1 MiB combined. Each side is limited to 8,192 pixels and the area to 16,777,216 pixels. Kora supplies the images directly to the client.
- **Skills.** Choose up to 16 committed UTF-8 files named `SKILL.md`, at most 256 KiB combined. Name the skill in the prompt and specify the expected checks. Use relative paths inside this commit for both lists. Symlinks and parent paths are rejected.
- **Web.** Codex supports native web search. Both clients can run network tools such as `curl`. Pi can also use a configured search server. This mode has no domain filter.
- **MCP.** The default is off. To allow your native servers, add `"mcp": True` to the Python project mapping above as well as the node. Codex uses enabled user servers. Pi uses your private `~/.pi/agent/mcp.json` if present. Check that it is your regular file and run `chmod 600 ~/.pi/agent/mcp.json` if needed. Review what these servers can do before enabling them. This setting controls integration with the client. A shell command can still call external programs.

## Run and review

The operator can publish and start the graph from the personal CLI. `kora run` starts the version it deploys. For a published version, use `kora trigger verify_change --graph-version gv_ID --json`. The standard Kora MCP credential can compile the source and read results. It cannot publish or start coding graphs. Console launch, schedules, webhooks and team execution are unavailable for these graphs.

```sh
kora run graph.py --idempotency-key fix-1 --timeout 600 --json
```

Save the run and attempt IDs. Reuse the same idempotency key for a retry of the same request. A CLI wait timeout leaves the run active. Follow it with `kora events run_ID --json` and `kora result run_ID --json`. Each coding attempt has up to 15 minutes, subject to shorter workflow and lease deadlines.

Replace `att_ID` with the coding step's `attempt_id` from events. Run the checks below from the original project root. They leave the checkout unchanged.

```sh
attempt=att_ID
worktree="$HOME/src/worktrees/$(basename "$project")/kora-${attempt#att_}"
git -C "$worktree" status --short
if test -s "$worktree.patch"; then
  git apply --stat "$worktree.patch"
  git apply --check "$worktree.patch"
fi
```

A successful step saves a private patch up to 8 MiB, including new non-ignored files. An empty file means there is no diff. Review the patch and repeat the checks independently. Kora validates the JSON answer. A successful answer alone does not prove the tests passed. After failure or cancellation a partial worktree may remain. Kora keeps worktrees and branches for inspection and does not automatically apply, push or open a pull request.

Stop the service when finished. This preserves the run history. You can remove each reviewed worktree with `git worktree remove "$worktree"` once you have saved your edits. Git refuses to remove a dirty worktree by default.

```sh
kora down
unset KORA_PERSONAL_CODING KORA_STATE_DIR
```
