import json
import sys

request = json.load(sys.stdin)
if request["secrets"]:
    raise SystemExit(1)
sys.stdout.write(json.dumps({"value": request["input"]["data"]["value"] + 1}))
