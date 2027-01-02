from pydantic import BaseModel

from kora.graph import (
    PARAMS,
    Copy,
    Export,
    Input,
    Project,
    Runtime,
    graph,
    node,
    select,
    subgraph,
)


class Row(BaseModel):
    id: str


@subgraph
def copy_row() -> Export:
    row = node.transform(
        "copy",
        inputs=[Input("item", PARAMS)],
        op=Project([Copy("id", "item.id")]),
        output_schema=Row,
    )
    return Export("result", row.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def copy_ids() -> None:
    _rows = node.fan_out("rows", items=select(PARAMS, "items"), body=copy_row)
