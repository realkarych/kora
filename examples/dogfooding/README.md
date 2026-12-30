# Use Kora on Kora's backlog

Can a maintainer spend fewer active minutes per accepted repair without
sacrificing acceptance, quality or budget? This pack provides two Personal
graphs and a private worksheet for that question. It contains no pilot results.

| Pick a task in realkarych/kora | What the graph delivers |
| --- | --- |
| [CI triage](ci_triage/README.md) | A diagnosis checked against a literal quote and a separate rerun, with one proposed test file or an escalation. |
| [Contract fix](contract_fix/README.md) | A local patch for run discovery, a check against independent evidence and a human review wait. |

## Rehearse offline

From a trusted checkout with the [development environment](../../design/verification.md)
installed, run the following commands. Tests use SQLite, recorded Codex replies,
temporary Git repositories and synthetic check receipts. No provider, GitHub
account, network service or live pilot is required.

```sh
uv run --no-sync kora compile examples/dogfooding/ci_triage/graph.py --format json
uv run --no-sync kora compile examples/dogfooding/contract_fix/graph.py --format json
KORA_TEST_DATABASES=sqlite uv run --no-sync pytest -q tests/examples
```

Live Personal runs spend quota and run with the operator's permissions.
Use only trusted, reviewed inputs and code. Remove secrets and private data
before submitting anything. The graphs use [Personal extensions](../../docs/src/content/docs/extensions.md).
The operator installs the pinned checker for each deployment. Recheck the
hash with `shasum -a 256` after any edit, update the pin and redeploy.

## Stage 1 · Calibrate on 4–6 pairs

Choose 8–12 distinct backlog issues across both classes. Pair tasks **within**
class by failure frequency, expected effort and affected surface. Record each
pair and randomly assign one issue to Kora and one to the usual workflow
before work begins. Keep the issue links, matching rationale, coin flip,
commit, graph version, acceptance checks and model budget in a private record.

For CI triage, choose incidents that need a merged repair. An engineer takes
the diagnosis through repair and review. For a contract fix, require existing
documented behavior and a single eligible file. Keep escalations, refusals,
cancellations, rejections and manual takeovers in their original arms.
A diagnosis, green check or review recommendation alone earns no acceptance.

Use calibration to refine task selection, evidence collection and the graph.
Record all setup and maintenance effort. Freeze the graphs, checks, matching
rules, budget and time accounting before starting stage 2.

## Stage 2 · Compare 12 new pairs

Use a separate worksheet with 24 new tasks and the same random assignment
procedure. Apply identical quality checks and deadlines to both arms. Count
graph authoring and calibration improvements once in the pilot setup charge.
Carry forward those costs even though calibration tasks stay out of pilot
counts. Record ongoing maintenance once. Split shared overhead equally.

1. Start the seven-day clock at assignment. Require an independently verified
   head and its merge by the deadline. Record the actual merge SHA for a squash.
2. Follow each accepted repair for 14 days after merge. Record uninterrupted
   CI coverage, the first matching return, stress check, fix status and
   regression assessment. A return can have a different cause. Missing coverage
   leaves a clean outcome unconfirmed.
3. Track active person-minutes for 21 days from assignment, including all
   attempts and correction work. Exclude passive waiting. Reconcile all runs,
   attempts and known prices, including failures and retries, for both arms.

## Keep one private ledger per stage

Start at the repository root. Choose `pairs=4`, `5` or `6` for calibration
and `12` for the pilot. For practice, immediately add a `SYNTHETIC.md` marker
in the new directory and keep it with all copies.

```sh
umask 077
pairs=4
ledger=$(mktemp -d "$HOME/kora-ledger.XXXXXXXX")
cp examples/outcomes/template/groups.csv examples/outcomes/template/runs.csv "$ledger/"
awk -v n="$pairs" 'NR == 1 {print $0 ",class,review_min,rejected_min,post_merge_rework_min"}
  NR > 1 && NR <= 2*n+1 {print $0 ",,,,"}' examples/outcomes/template/tasks.csv > "$ledger/tasks.csv"
printf '%s\n' "$ledger"
```

Follow the [outcomes worksheet](../outcomes/README.md) for UTC timestamps,
PR evidence, run inventory, prices, per-arm setup and budget. Assign a unique
issue alias to each task. Keep issue and evidence links separately. Set
`class` to `ci_triage` or `contract_fix`. Use **disjoint** minute entries
in this extended `tasks.csv` so each person's time is counted once.

| Column | Active minutes |
| --- | --- |
| `work_min` | Investigation and implementation, including manual takeovers |
| `review_min` | Human review and verification |
| `rejected_min` | Work discarded or rejected, including failed attempts |
| `rework_min` | Corrections outside the accepted fix's observation period |
| `post_merge_rework_min` | Corrections during the accepted fix's 14 days, zero if unaccepted |

Enter explicit zeros for confirmed absence and leave unknowns blank. After
updating the records, select the matching stage and supply the snapshot time.

```sh
stage=calibration
uv run --no-sync python -m examples.dogfooding.pilot_ledger "$stage" "$ledger" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
```

The [evaluator](pilot_ledger.py) reuses the outcomes accounting rules.
Read each arm's `known_minutes`, `accepted`, `acceptance_rate` and
`minutes_per_accepted`. Zero acceptances or incomplete time or acceptance
records suppress the ratio. Compare `returned` with `recurrence_assessed`,
`quality_unknown`, regressions and post-merge rework. A partial price contributes
only its known amount. Any pricing or inventory gap leaves `total_usd` null.

This command checks the worksheet arithmetic. Without cost exports it reports
`kora_cost_exports_checked=0` and keeps `benefit_blocked=true`.

## Check Kora costs offline

Independently inventory the runs for this stage using the task links,
[`kora runs` and `kora events`](../outcomes/README.md#reconcile-both-groups).
Follow all pages. Confirm that each run finished **before** collecting its
cost. The cost response has attempt states but lacks the run status.

Create one private directory for this snapshot. Keep it outside Git and
separate from the worksheet and other stages.

```sh
umask 077
costs=$(mktemp -d "$HOME/kora-costs.XXXXXXXX")
```

For each Kora run in the Kora arm, set `run` to its actual ID and save the
unedited CLI output. This collection step contacts the configured service.

```sh
kora cost "${run:?}" --namespace default --json > "${costs:?}/$run.json"
```

In `runs.csv`, use the full `run_` ID and all space-separated attempt IDs,
including failures and retries. Use the [cost row helper](../outcomes/README.md#prepare-one-cost-row-offline)
with `--terminal "$run"` to check the amount and coverage. For other tools
in the Kora arm, use a unique `external-` alias such as `external-editor42`
in the existing `run` column and keep the original ID privately. These rows
still count toward inventory and budget. The usual arm keeps its own IDs.
Check external tools and the usual arm independently.

With the worksheet and exports held fixed, run the following from the
checkout. Passing `--terminal-costs` confirms you checked run completion.

```sh
uv run --no-sync python -m examples.dogfooding.pilot_ledger "$stage" "$ledger" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --terminal-costs "$costs"
```

The [check](cost_audit.py) matches IDs inside the files. Supply 1–128 regular
files, up to 4 MiB per CLI export and 32 MiB together. Each decoded cost
response must fit Kora's 1 MiB limit. Exit 2 means invalid input. Check for
missing, extra or duplicate runs, mismatched attempts, unsettled work,
snapshots taken before assignment or after the cutoff, or differences in
known USD or coverage. Refresh the entire snapshot after late reports. A matching
partial price or unknown subscription cost still leaves `total_usd` null.

`kora_cost_exports_checked` counts matches. Calibration and marked synthetic
exercises always block a benefit claim. The [synthetic 80 versus 100 minutes](../outcomes/README.md)
illustrate arithmetic only. Even with `benefit_blocked=false`, the source
remains an `unverified_worksheet`. The files cannot authenticate a run,
prove model use or acceptance, or reveal work absent from both sources.
Verify freshness, task links, graph versions, assignments, time, budget,
reviewed heads, merges and follow-up CI independently for both classes.
