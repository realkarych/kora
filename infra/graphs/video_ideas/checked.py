import json
import re
import sys
from typing import cast
from urllib.parse import quote

DISALLOWED_TEXT = re.compile(
    r"@|<[A-Za-z/!?]|<!--|-->|`{3,}|~{3,}|(?:https?|ftp)://|mailto:|www\."
    r"|\]\(|\]\[|\]:|\.(?:webm|mkv|mp4|mov)\b|\d+\.\d{6}\s*s\b",
    re.IGNORECASE,
)
OBSERVATION_TEXT = re.compile(r"(?:0|[1-9]\d{0,7})\.\d{6} s: \S.*", flags=re.ASCII)
KEY_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,127}")


def _mapping(value: object, message: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(message)
    return cast("dict[str, object]", value)


def _items(value: object, message: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(message)
    return cast("list[object]", value)


def relative_path(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.isprintable()
        or value.startswith("/")
        or "\\" in value
        or ".." in value.split("/")
    ):
        raise ValueError("Invalid video path")
    return quote(value)


def observations(
    raw_files: object,
    raw_readings: object,
    raw_indices: object,
) -> dict[str, str]:
    files = _items(raw_files, "Invalid video positions")
    readings = _items(raw_readings, "Invalid video positions")
    raw_positions = _items(raw_indices, "Invalid video positions")
    if len(readings) != len(raw_positions):
        raise ValueError("Invalid video positions")
    indices: list[int] = []
    for item in raw_positions:
        if type(item) is not int or not 0 <= item < len(files):
            raise ValueError("Invalid video positions")
        indices.append(item)
    if sorted(set(indices)) != indices:
        raise ValueError("Invalid video positions")

    evidence: dict[str, str] = {}
    for number, (slot, raw_reading) in enumerate(
        zip(indices, readings, strict=True), 1
    ):
        entry = _mapping(files[slot], "Invalid video positions")
        reading = _mapping(raw_reading, "Invalid video positions")
        path = relative_path(entry.get("file"))
        ideas = _items(reading.get("ideas"), "Invalid video positions")
        for index, raw_item in enumerate(ideas, 1):
            item = _mapping(raw_item, "Invalid video positions")
            text = item.get("observation")
            if (
                isinstance(text, str)
                and text.isprintable()
                and OBSERVATION_TEXT.fullmatch(text)
            ):
                safe = re.sub(r"<(?=[A-Za-z/!?])", "&lt;", text.replace("@", "%40"))
                evidence[f"{number}.{index}"] = f"    {path}   {safe}"
    return evidence


def line(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or DISALLOWED_TEXT.search(value)
    ):
        raise ValueError("Expected plain issue text")
    return value.strip()


def checked(raw_proposals: object, evidence: dict[str, str]) -> dict[str, object]:
    proposals = _items(raw_proposals, "Invalid checker input")
    issues: dict[str, dict[str, str]] = {}
    for raw_proposal in proposals:
        proposal = _mapping(raw_proposal, "Invalid issue key or observation reference")
        key = proposal.get("key")
        raw_sources = _items(
            proposal.get("sources"), "Invalid issue key or observation reference"
        )
        if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
            raise ValueError("Invalid issue key or observation reference")
        sources: list[str] = []
        for ref in raw_sources:
            if not isinstance(ref, str) or ref not in evidence:
                raise ValueError("Invalid issue key or observation reference")
            sources.append(ref)
        if not 1 <= len(sources) <= 3 or len(set(sources)) != len(sources):
            raise ValueError("Invalid issue key or observation reference")
        citations = "\n".join(evidence[ref] for ref in sources)
        title = line(proposal.get("title"))
        body = (
            f"{line(proposal.get('problem'))}\n\n"
            f"**Example**\n\n{line(proposal.get('example'))}\n\n"
            f"**How to verify**\n\n{line(proposal.get('verify'))}\n\n"
            f"**Observations**\n\n{citations}"
        )
        issues.setdefault(key, {"key": key, "title": title, "body": body})
    return {
        "outcome": "pass" if issues else "incomplete",
        "items": list(issues.values()),
    }


def main() -> None:
    try:
        request = _mapping(json.load(sys.stdin), "Invalid checker input")
        inputs = _mapping(request.get("input"), "Invalid checker input")
        sources = _mapping(inputs.get("sources"), "Invalid checker input")
        readings = _mapping(inputs.get("observations"), "Invalid checker input")
        proposals = _mapping(inputs.get("proposals"), "Invalid checker input")
        evidence = observations(
            sources.get("items"), readings.get("items"), readings.get("indices")
        )
        result = checked(proposals.get("ideas"), evidence)
    except (json.JSONDecodeError, UnicodeDecodeError):
        sys.stderr.write("Invalid JSON input\n")
        raise SystemExit(1) from None
    except ValueError as error:
        sys.stderr.write(f"{error}\n")
        raise SystemExit(1) from None
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
