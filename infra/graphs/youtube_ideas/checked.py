import json
import re
import sys
from typing import cast

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
UNSAFE = re.compile(
    r"@|<[A-Za-z/!?]|--!?>|\x60{3,}|~{3,}|\]\s*[(\[:]|://|www\.|mailto:|\\"
    r"|(?:^|[\s(\x60])(?:[~.]{0,2}/|#\d+)|\d+:\d\d\b"
    r"|\b(?:[\w-]+\.)+(?:org|com|net|io|ai|dev|app|ru|me)\b",
    re.IGNORECASE,
)


def timestamp(second: int) -> str:
    minutes, seconds = divmod(second, 60)
    hours, minutes = divmod(minutes, 60)
    prefix = f"{hours}:{minutes:02}" if hours else str(minutes)
    return f"{prefix}:{seconds:02}"


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    return cast("dict[str, object]", value)


def items(value: object, limit: int) -> list[object]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("Expected a bounded list")
    return cast("list[object]", value)


def line(value: object, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or not value.isprintable()
        or UNSAFE.search(value)
    ):
        raise ValueError("Expected plain issue text")
    return value.strip()


def observations(
    sources: dict[str, object], readings: dict[str, object]
) -> tuple[list[dict[str, str]], dict[str, str]]:
    videos = items(sources.get("items"), 10)
    results = items(readings.get("items"), 10)
    if len(results) != len(videos):
        raise ValueError("Missing viewing results")
    watched: list[dict[str, str]] = []
    evidence: dict[str, str] = {}
    for number, (source, raw) in enumerate(zip(videos, results, strict=True), 1):
        video = mapping(source).get("id")
        reading = mapping(raw)
        if (
            not isinstance(video, str)
            or not VIDEO_ID.fullmatch(video)
            or video != reading.get("id")
        ):
            raise ValueError("Video identity mismatch")
        duration = reading.get("duration")
        error = reading.get("error")
        rows = items(reading.get("evidence"), 3)
        if type(duration) is not int or not isinstance(error, str):
            raise ValueError("Invalid viewing result")
        if not rows and duration == 0 and error.strip():
            continue
        if error or not rows or not 1 <= duration <= 86400:
            raise ValueError("Incomplete viewing result")
        watched.append({"id": video})
        for index, raw_entry in enumerate(rows, 1):
            entry = mapping(raw_entry)
            second = entry.get("second")
            if type(second) is not int or not 0 <= second < duration:
                raise ValueError("Timestamp outside video")
            observation = line(entry.get("observation"), 220)
            workflow = entry.get("workflow")
            if type(workflow) is not bool:
                raise ValueError("Missing workflow classification")
            if not workflow:
                continue
            url = f"https://www.youtube.com/watch?v={video}&t={second}s"
            evidence[f"{number}.{index}"] = (
                f"- [Watch at {timestamp(second)}]({url}) {observation}"
            )
    return watched, evidence


def issues(
    proposals: dict[str, object], evidence: dict[str, str]
) -> list[dict[str, str]]:
    drafts: dict[str, dict[str, str]] = {}
    citations: dict[str, list[str]] = {}
    for raw in items(proposals.get("ideas"), 3):
        idea = mapping(raw)
        key = idea.get("key")
        references = items(idea.get("sources"), 3)
        if not isinstance(key, str) or not KEY.fullmatch(key) or not references:
            raise ValueError("Invalid concept key or missing evidence")
        title = line(idea.get("title"), 160)
        body = (
            f"{line(idea.get('problem'), 240)}\n\n"
            f"**Example**\n\n{line(idea.get('example'), 320)}\n\n"
            f"**How to verify**\n\n{line(idea.get('verify'), 320)}\n\n"
            "**Observed on YouTube**"
        )
        drafts.setdefault(key, {"key": key, "title": title, "body": body})
        links = citations.setdefault(key, [])
        seen: set[str] = set()
        for ref in references:
            if not isinstance(ref, str) or ref not in evidence or ref in seen:
                raise ValueError("Unknown observation")
            seen.add(ref)
            if len(links) < 3 and evidence[ref] not in links:
                links.append(evidence[ref])
    for key, draft in drafts.items():
        draft["body"] += "\n\n" + "\n".join(citations[key])
    return list(drafts.values())


def checked(inputs: dict[str, object]) -> dict[str, object]:
    watched, evidence = observations(
        mapping(inputs.get("sources")), mapping(inputs.get("readings"))
    )
    proposals = issues(mapping(inputs.get("proposals")), evidence)
    return {
        "outcome": "pass" if proposals else "incomplete",
        "items": proposals,
        "watched": watched,
    }


def main() -> None:
    try:
        request = mapping(json.load(sys.stdin))
        result = checked(mapping(request.get("input")))
    except (ValueError, RecursionError):
        sys.stderr.write("Invalid viewing result or issue proposal\n")
        raise SystemExit(1) from None
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
