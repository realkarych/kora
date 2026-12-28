import json
import sys

request = json.load(sys.stdin)
sys.stdout.write(
    json.dumps(
        {"outcome": "pass" if request["input"]["data"]["value"] == 42 else "fail"}
    )
)
