from kora.ir.json import JsonObject
from tests.support.github_host import Reply, response


def issue_node(number: int, body: str = "") -> JsonObject:
    return {
        "__typename": "Issue",
        "number": number,
        "fullDatabaseId": str(3_000_000_000 + number),
        "createdAt": "2026-12-31T00:00:00Z",
        "body": body,
    }


def issue_page(
    *nodes: JsonObject, total: int | None = None, more: bool = False
) -> JsonObject:
    return {
        "totalCount": len(nodes) if total is None else total,
        "pageInfo": {
            "hasNextPage": more,
            "endCursor": f"opaque+/{nodes[-1].get('number')}=" if nodes else None,
        },
        "nodes": list(nodes),
    }


def history_reply(**pages: JsonObject) -> Reply:
    repository: JsonObject = {
        "fullDatabaseId": "32",
        "nameWithOwner": "team/widgets",
        **pages,
    }
    return response(200, {"data": {"repository": repository}})


def history_reads(*pages: JsonObject) -> list[Reply]:
    return [history_reply(issues=page) for page in pages] + [
        history_reply(**dict(zip("abcd", pages[start : start + 4], strict=False)))
        for start in range(0, len(pages), 4)
    ]


def single_history(item: JsonObject | None) -> list[Reply]:
    if item is None:
        return history_reads(issue_page())
    number, body = item["number"], item["body"]
    assert type(number) is int
    assert isinstance(body, str)
    return history_reads(issue_page(issue_node(number, body)))
