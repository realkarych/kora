from pydantic import BaseModel

from kora.graph import (
    PARAMS,
    Constant,
    Copy,
    Harness,
    Input,
    JsonType,
    Project,
    Runtime,
    Schema,
    StructuredOutput,
    graph,
    node,
)
from kora.policy import Retry, RetryOn, TriggerRule


class Answer(BaseModel):
    text: str


@graph(namespace="default", runtime=Runtime.LOCAL, params=Schema(type=JsonType.OBJECT))
def typed() -> None:
    extract = node.agent(
        "extract",
        harness=Harness.CODEX,
        prompt="Return a note.",
        inputs=[Input(name="data", source=PARAMS)],
        outputs=[StructuredOutput("note")],
        output_schema=Answer,
        retry=Retry(max_attempts=2, retry_on=[RetryOn.ARTIFACT_INVALID]),
    )
    _finish = node.transform(
        "finish",
        inputs=[Input("draft", extract.port)],
        op=Project(
            fields=[
                Copy("answer", path="draft.text"),
                Constant("payload", {"label": "other", "values": [True, None, -2.5]}),
            ]
        ),
        output_schema=Schema(type=JsonType.OBJECT),
        trigger_rule=TriggerRule.ALL_SUCCESS,
    )
