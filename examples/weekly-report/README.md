# Weekly feedback report

The [graph](graph.py) groups customer messages by topic, then counts distinct customers in each group. It ranks topics by the number of distinct `customer_id` values, highest first. Ties go in alphabetical order by topic, so `billing` comes before `delivery` when their counts match.

For Kora 0.1.3, keep the example’s `billing` and `delivery` choices. On `master`, the built-in `feedback_report` command reads the allowed topics from the agent’s output schema. To adapt this graph for a warehouse, change the prompt, set `enum=["warehouse", "damage", "returns"]` and increase `max_items` to 3. Use up to 128 distinct topics with the same syntax as message IDs. Each run keeps the choices in its graph version.

After deploying the graph, try a batch with two messages from the same customer.

```sh
kora trigger weekly_report --param 'messages=[{"id":"M1","customer_id":"A","text":"My parcel is late."},{"id":"M2","customer_id":"A","text":"Still waiting for my parcel."}]'
```

If both messages are classified as `delivery`, the report should list both IDs and count one customer. See the [report contract](../../design/graph.md#built-in-feedback-report) for validation rules.

## Gate a release on saved runs

Save the [comparison request](../../design/evals.md#compare-saved-runs) for two versions of `weekly_report` as `comparison.json`. A completed comparison exits successfully even when cases regress. Install `jq` and use `jq -e` in CI to fail on any regression or incomplete case.

```sh
kora eval compare weekly_report --namespace default --json <comparison.json >report.json &&
  jq -e '.counts.regressed == 0 and .counts.incomplete == 0' report.json
```
