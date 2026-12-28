import json
import sys

request = json.load(sys.stdin)
if not request["secrets"]["token"] or not request["step_idempotency_key"]:
    raise SystemExit(1)
sys.stdout.write(json.dumps({"value": request["input"]["data"]["value"] + 1}))
