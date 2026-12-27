import json
import sqlite3
import sys
from contextlib import closing
from typing import TypedDict, cast


class Request(TypedDict):
    input: dict[str, int]
    secrets: dict[str, str]
    step_idempotency_key: str


request = cast(Request, json.load(sys.stdin))
key = request["step_idempotency_key"]
score = request["input"]["score"]
database = request["secrets"]["secret://file/scores"]
with closing(sqlite3.connect(database)) as connection, connection:
    connection.execute(
        "INSERT INTO scores VALUES (?, ?) ON CONFLICT(id) DO NOTHING", (key, score)
    )
    stored = connection.execute("SELECT score FROM scores WHERE id = ?", (key,))
    if stored.fetchone() != (score,):
        sys.exit(1)
json.dump({"accepted": True}, sys.stdout)
