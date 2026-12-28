import json
import sys

request = json.load(sys.stdin)
sys.stdout.write(json.dumps({"value": request["input"]["data"]["value"]}))
