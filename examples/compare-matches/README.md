# Compare ticket matches or intersect lists

The [ticket graph](graph.py) sends two agent answers to the fixed `feedback_report` command. To find IDs common to three or more lists, use the built-in [merge operation](../../design/graph.md#built-in-data-operations) with `mode="intersect"`.

## Intersect three lists

Save this graph as `common_ids.py`. It takes the lists directly as parameters and needs no model turn.

```python
from pydantic import BaseModel

from kora import graph, node, select


class Signals(BaseModel):
    orders: list[str]
    amounts: list[str]
    cards: list[str]


class Matches(BaseModel):
    ids: list[str]


@graph(namespace="default", runtime="local", params=Signals)
def common_ids() -> None:
    common = node.transform(
        "common",
        op="merge",
        inputs={
            "orders": select("$params", "orders"),
            "amounts": select("$params", "amounts"),
            "cards": select("$params", "cards"),
        },
        spec={"mode": "intersect", "field": "ids"},
        output_schema=Matches,
    )
```

With the [personal service](../../README.md#personal-cli-quickstart) running, try these lists.

```sh
kora run common_ids.py --idempotency-key common-001 \
  --param 'orders=["Z","B","A","B"]' --param 'amounts=["B","Z","C"]' \
  --param 'cards=["B","D","Z"]'
```

Expect `{"ids":["Z","B"]}`. Each common ID appears once, in the order of the first declared merge input (`orders`). With a fresh key, try `--param 'cards=[]'` for an empty result. Omitting `cards` fails input validation.

If three agents produce the lists, bind each input to its agent’s IDs, for example `select(orders.summary, "ids")`. The stock personal worker runs one attempt at a time even when all three agents are ready. The merge waits for all required outputs. Feed `common.output` to the next step to pass only the intersection. The [recorded audit example](../../tests/api/test_personal_dag_fan_in.py) also checks empty and invalid answers.

## Compare keys in two lists

For records, `op="compare"` with `spec={"mode": "sets"}` compares membership by `id` alone. **Changes to other fields never appear in `conflicts`.** If `{"id":"amount","sql_type":"INT"}` becomes `{"id":"amount","sql_type":"TEXT"}`, `both` contains `"amount"` and `conflicts` is empty.

Use `spec={"mode": "sets", "id": "sql_type"}` only to compare type membership when each type is unique within each list. Duplicate keys fail validation during execution. If two columns swap types, both sets of types stay the same. To detect those edits, compare the fields for each column ID.
