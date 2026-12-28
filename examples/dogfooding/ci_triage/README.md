# Triage a Kora CI failure

Use incidents such as [#2638](https://github.com/realkarych/kora/issues/2638),
[#2584](https://github.com/realkarych/kora/issues/2584) and
[#2173](https://github.com/realkarych/kora/issues/2173) to find comparable
backlog work. The example below uses a synthetic pytest excerpt.

Collect a sanitized failure summary and a separate rerun at the same commit
and job configuration. Preserve the exact pytest line, including the node ID
and exception. Use an empty rerun string if unavailable. Never run commands
copied from a log.

Start a trusted [Personal installation](../../../docs/src/content/docs/install.md)
with Codex. Run from the repository root with the same `KORA_STATE_DIR`
as the service. Review the [graph](graph.py) and [checker](check.py) first.
Triggering sends both excerpts to the model and uses subscription quota.

```sh
example=examples/dogfooding/ci_triage
version=$(kora deploy "$example/graph.py" --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["graph_version_id"])')
kora extensions install "$version" check "$example/check.py"
kora trigger kora_ci_triage --graph-version "$version" --wait --json \
  --param 'issue=2638' --param 'job="SQLite"' \
  --param 'log="FAILED tests/api/test_run_list.py::test_discovery - AssertionError: expected one run"' \
  --param 'rerun="FAILED tests/api/test_run_list.py::test_discovery - AssertionError: expected one run"'
```

The checker requires a literal quote from the original failure line, the
matching assertion or timeout class and one identical failure on rerun.
`propose_single_file_fix` names the test file to investigate. Review the
underlying cause, preserve the assertion and escalate any broader change.
Repeating a failure cannot establish flakiness or prove the test is at fault.

Try `--param 'rerun="1 passed"'`. Expect `escalate` even for a sound diagnosis.
Missing or invented evidence, ambiguous logs and runner faults also escalate.
Read the final action even if the run succeeds. There is no editing or
publication step. Record subsequent manual work in the [ledger](../README.md).
