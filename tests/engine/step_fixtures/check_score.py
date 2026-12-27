import json
import sys
from typing import TypedDict, cast


class Request(TypedDict):
    input: dict[str, int]


request = cast(Request, json.load(sys.stdin))
score = request["input"]["score"]
if score < 50:
    sys.exit(1)
json.dump({"accepted": True}, sys.stdout)
