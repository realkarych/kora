# Weekly feedback report

The [graph](graph.py) groups customer messages by topic, then counts distinct customers in each group. It ranks topics by the number of distinct `customer_id` values, highest first. Ties go in alphabetical order by topic, so `billing` comes before `delivery` when their counts match.

The built-in `feedback_report` command in `groups` mode supports only `billing` and `delivery`. Keep the prompt and the `topic` enum within those two choices. Adding a topic such as `latency` to the schema fails validation with `IR028`.

After deploying the graph, try a batch with two messages from the same customer.

```sh
kora trigger weekly_report --param 'messages=[{"id":"M1","customer_id":"A","text":"My parcel is late."},{"id":"M2","customer_id":"A","text":"Still waiting for my parcel."}]'
```

If both messages are classified as `delivery`, the report should list both IDs and count one customer. See the [report contract](../../design/graph.md#data-flow) for validation rules.
