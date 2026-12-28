# Choose a task

**Why did checkout fail?** Start with a synthetic log from `test_order_ready_banner`. Decide where to look, reproduce a race, then find out whether a proposed change really helps. The exercises use synthetic data and leave GitHub untouched.

| Task | Start here | What to check |
| --- | --- | --- |
| Exercise all five Personal extensions | [Personal extensions](personal-extensions/README.md) · offline | Resume a waiting run and inspect a simulated publication receipt. |
| Decide what a failed job may trigger | [CI intake](ci-intake/README.md) · offline | Only the authorized `kora-fix` label requests a fix. A direct CI event can ask for a diagnosis. |
| Choose the next step from one log | [ci_decision](ci-decision/README.md) · one Codex step on a personal Mac | Check the action and quote on [three cases](ci-decision/README.md#try-one-log-at-a-time). [Team handoff](ci-decision/README.md#hand-a-reviewed-version-to-a-teammate) uses a pinned release. |
| Ask a second agent to check the diagnosis | [ci_triage](ci-triage/graph.py) · two Codex steps on a personal Mac or a Team server with a local worker | [Run the chain](#get-a-second-opinion-on-apple-silicon). Read `supported` even when the run succeeds. |
| Catch an invented quote before review | [checked-review](checked-review/rehearse.py) · offline | [Compare recorded answers](#start-without-a-model). The [Inbox exercise](checked-review/README.md) uses a separate test installation. |
| Reproduce the race and check a proposed fix | [flaky test](flaky-test/README.md) · offline | Wait for the update. Check the original assertion and a missing event. |
| Spot a regression hidden by an unchanged score | [compare two diagnoses](ci-decision/README.md#check-a-change-to-the-graph) · offline | Compare the target and every control. A [separate graph](ci-decision/improve.py) can ask for human review on Team. |
| Decide whether the team saved time | [pilot worksheet](outcomes/README.md) · offline | Include failed attempts, reviewer time and returns after merge. |

Kora maintains these examples in Git. Your team owns the copy it adopts. Record the source commit, path and Kora version. Review changes in Git. A team needs its own grants, enabled graph account and compatible worker. The [Compose stack](../docs/src/content/docs/team-setup.md) starts a worker. Agent steps need a separate harness installation and model access.

## Start without a model

Use a trusted Kora checkout matching your [installation](../docs/src/content/docs/install.md). Run commands from the repository root. On macOS or Linux, inspect the commit and compile the graph without executing it, deploying it or spending quota.

```sh
kora --version
git rev-parse HEAD
git status --short -- examples
kora compile examples/ci-decision/graph.py --format json
```

For interactive practice, use the Python interpreter from the source install below. For a package, substitute the bundle’s `runtime/bin/python3.11`.

```sh
"$HOME/.local/share/kora/app/bin/python" -I -B examples/checked-review/rehearse.py
```

Judge two support answers with `accept` or `reject`, then choose 1, 2 or 3 for each CI log. Look for the invented runner quote in B. The exercise saves nothing. Type `q` to stop.

## Get a second opinion on Apple silicon

After [Codex sign-in](../docs/src/content/docs/install.md), run `kora setup` in a personal shell. Personal agents can use your shell and network. Use only trusted graphs and synthetic inputs. Each agent step sends the log to the model and spends subscription quota. Publishing a new version changes the default for `default/ci_triage`.

```sh
kora run examples/ci-triage/graph.py \
  --idempotency-key triage-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

The first agent classifies the failure and quotes the log. The second receives that draft and the original log. Read `output.supported` and `output.next_step` at `check_evidence`. If unsupported, inspect the original log before acting. A second opinion cannot establish a race. To recover a lost reply, repeat the unchanged command with the same key. Save the run ID and use a fresh key for new work.

## More examples

Without a checkout, preview [feedback](feedback/README.md) with `kora demo`. After personal setup, `kora demo --run` spends subscription quota and can change the default version of `feedback`. Expect `delivery` for M1 and M4, `billing` for M2 and M3. Repeat the same command to recover the saved run.

| Task | Example and environment |
| --- | --- |
| Count customers or schedule a report | [weekly_report](weekly-report/README.md) and [Friday schedule](friday-report/README.md) · personal Mac |
| Route a request or compare suggestions | [match_request](match-request/graph.py) and [compare_matches](compare-matches/README.md) · personal Mac |
| Try Kora on its own backlog | [Dogfooding](dogfooding/README.md) · Personal CI triage, a checked contract repair and a paired pilot ledger |
| Edit a trusted project | [local coding](local-coding/README.md) · personal Mac with a registered repository |
| Review an answer in Inbox | [review](review/graph.py) · team profile with an enabled account and worker |
| Evaluate a classifier | [support_topic](support-topic/evals/README.md) · recorded team exercise |
| Inspect command checks and approvals | [walking skeleton](walking-skeleton/graph.py), [SQL selection](sql_orders/graph.py), [local Git review](live-claude-local-git/graph.py) · compile offline |

Check the namespace and graph name before deploying. Both `review` and `feedback` declare `default/feedback`. Likewise, `checked-review` and `support-topic` share `default/support_topic`. Keep the test installations separate to avoid switching the wrong default.

See the [English](../docs/src/content/docs/examples.md) and [Russian](../docs/src/content/docs/ru/examples.md) guides for setup and checks.
