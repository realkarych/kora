from kora.artifacts import StructuredOutput

from kora import graph, node


@graph(namespace="default", runtime="local", params={"type": "object"})
def repair() -> None:
    _change = node.agent(
        "change",
        harness="codex",
        coding={
            "repo": "demo",
            "rev": "0123456789abcdef0123456789abcdef01234567",
            "images": ["sample.png"],
            "skills": [".agents/skills/qa-check/SKILL.md"],
        },
        prompt="""Fix total in answer.py. Leave the tests intact.
Follow the qa-check skill, including its file output.
Read the label of the blue bottom-left button in the attached screenshot.
Read the title from https://example.com/ using curl with a 15 second timeout.
Send no project data. Stay in this checkout. Do not commit or push.
Return the button label, page title and whether the tests passed.""",
        inputs={"data": "$params"},
        output={"summary": StructuredOutput},
        output_schema={
            "type": "object",
            "properties": {
                "button": {"type": "string"},
                "title": {"type": "string"},
                "tested": {"type": "boolean"},
            },
            "required": ["button", "title", "tested"],
            "additionalProperties": False,
        },
    )
