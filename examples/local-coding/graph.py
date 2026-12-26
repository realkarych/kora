from pydantic import BaseModel

from kora.dsl import PARAMS, Coding, Harness, Input, Runtime, graph, node


class Result(BaseModel):
    button: str
    title: str
    tested: bool


@graph(namespace="default", runtime=Runtime.LOCAL)
def repair() -> None:
    _change = node.agent(
        "change",
        harness=Harness.CODEX,
        coding=Coding(
            repo="demo",
            rev="0123456789abcdef0123456789abcdef01234567",
            images=["sample.png"],
            skills=[".agents/skills/qa-check/SKILL.md"],
        ),
        prompt="""Fix total in answer.py. Leave the tests intact.
Follow the qa-check skill, including its file output.
Read the label of the blue bottom-left button in the attached screenshot.
Read the title from https://example.com/ using curl with a 15 second timeout.
Send no project data. Stay in this checkout. Do not commit or push.
Return the button label, page title and whether the tests passed.""",
        inputs=[Input("data", PARAMS)],
        output_schema=Result,
    )
