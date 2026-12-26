import re
from datetime import datetime
from typing import Final, Literal

from kora.ir.cost import MAX_TOKEN, TokenField, UsageCoverage, UsageRow
from kora.ir.json import JsonObject, JsonValue
from kora.protocols.harness import UsageData
from kora.runner.usage import UsageLedger

_STAGES: Final = ("start", "delta", "end")
_MAX_RESPONSES: Final = 2
_UTC: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z"
)
_COUNTS: Final[tuple[TokenField, ...]] = (
    "input_tokens",
    "cached_input_tokens",
    "cache_creation_tokens",
    "output_tokens",
    "reasoning_tokens",
)
_PROGRESS_FIELDS: Final = frozenset(("kind", "response", "model", "stage"))
_HEADER: Final = _PROGRESS_FIELDS | {"gap", "observed_at"}
_CACHE_FIELDS: Final = frozenset(("cache_5m", "cache_1h"))
_FIELDS: Final = _HEADER | frozenset(_COUNTS) | _CACHE_FIELDS


def _source_time(value: JsonValue) -> datetime | None:
    if isinstance(value, str) and _UTC.fullmatch(value) is not None:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


class PiUsage:
    def __init__(self, nonce: str, model: str, *, installed: bool = False) -> None:
        self._nonce = nonce
        self._model = model
        self._limit = 6 if installed else _MAX_RESPONSES
        self._progress = 4096 if installed else 0
        self._ledger = UsageLedger()
        self._response = 1
        self._stage = 0
        self._previous: dict[TokenField, int] = {}
        self._counts: dict[TokenField, int] = {}
        self._ttl: tuple[int, int] | None = None
        self._observed_at: datetime | None = None
        self._delta_output = False

    def note_gap(self) -> None:
        self._ledger.note_observation_gap()

    def finish_response(self) -> None:
        if self._stage != len(_STAGES):
            self.note_gap()

    def advance(self) -> None:
        self.finish_response()
        self._response += 1
        self._stage = 0
        for field, value in self._counts.items():
            self._previous[field] = self._previous.get(field, 0) + value
        self._counts = {}
        self._ttl = None
        self._observed_at = None
        self._delta_output = False

    def message_id(self) -> str:
        return f"pi-{self._nonce}-{self._response}"

    def accept(self, frame: JsonObject) -> bool:
        supplied = frame.keys()
        response, gap = frame.get("response"), frame.get("gap")
        if frame.get("stage") == "progress":
            if (
                self._progress == 0
                or self._stage != 1
                or supplied != _PROGRESS_FIELDS
                or frame["model"] != self._model
                or type(response) is not int
                or response != self._response
            ):
                return False
            self._progress -= 1
            return True
        if self._response > self._limit or self._stage >= len(_STAGES):
            return False
        if (
            not _HEADER <= supplied <= _FIELDS
            or type(response) is not int
            or response != self._response
            or frame["model"] != self._model
            or frame["stage"] != _STAGES[self._stage]
            or type(gap) is not bool
        ):
            return False
        is_end = frame["stage"] == "end"
        if is_end and (supplied != _HEADER or gap):
            return False
        observed_at = _source_time(frame["observed_at"])
        if observed_at is None and frame["observed_at"] is not None:
            return False
        if is_end:
            if observed_at != self._observed_at:
                return False
            if "input_tokens" not in self._counts or not self._delta_output:
                self.note_gap()
        elif not self._accept_counts(frame, observed_at, gap):
            return False
        self._stage += 1
        return True

    def _accept_counts(
        self, frame: JsonObject, observed_at: datetime | None, gap: bool
    ) -> bool:
        counts = self._counts.copy()
        has_observation = False
        unusable_cache_total = False
        delta_output = self._delta_output
        for field in _COUNTS:
            value = frame.get(field)
            if value is None:
                continue
            if (
                type(value) is not int
                or value < counts.get(field, 0)
                or value + self._previous.get(field, 0) > MAX_TOKEN
                or (
                    field == "reasoning_tokens"
                    and value > counts.get("output_tokens", 0)
                )
            ):
                gap = True
                unusable_cache_total |= field == "cache_creation_tokens"
                continue
            counts[field] = value
            has_observation = True
            delta_output |= field == "output_tokens" and frame["stage"] == "delta"
        total = counts.get("cache_creation_tokens")
        split = None if unusable_cache_total else self._cache_split(frame, total)
        if isinstance(split, tuple):
            ttl = split
            has_observation = True
        else:
            gap |= split is False
            ttl = self._retained_split(total)
        if has_observation:
            if observed_at is None:
                return False
            self._observe(counts, ttl, observed_at, gap)
            self._observed_at = observed_at
        elif gap:
            self.note_gap()
        self._counts, self._ttl, self._delta_output = counts, ttl, delta_output
        return True

    def _retained_split(self, total: int | None) -> tuple[int, int] | None:
        return self._ttl if self._ttl is not None and sum(self._ttl) == total else None

    def _cache_split(
        self, frame: JsonObject, total: int | None
    ) -> tuple[int, int] | Literal[False] | None:
        if not _CACHE_FIELDS & frame.keys():
            return None
        short, long = frame.get("cache_5m"), frame.get("cache_1h")
        if (
            type(short) is not int
            or type(long) is not int
            or not 0 <= short <= MAX_TOKEN
            or not 0 <= long <= MAX_TOKEN
            or short + long != total
            or (self._ttl is not None and (short < self._ttl[0] or long < self._ttl[1]))
        ):
            return False
        return short, long

    def _observe(
        self,
        counts: dict[TokenField, int],
        ttl: tuple[int, int] | None,
        observed_at: datetime,
        gap: bool,
    ) -> None:
        message_id = self.message_id()
        sequence = len(_STAGES) * (self._response - 1) + self._stage
        identity = f"{message_id}-{self._stage}"
        self._ledger.observe(
            UsageData(
                observation_id=identity,
                observation_sequence=sequence,
                observed_at=observed_at,
                message_id=message_id,
                model=self._model,
                input_tokens=counts.get("input_tokens", 0),
                cached_input_tokens=counts.get("cached_input_tokens", 0),
                cache_creation_tokens=counts.get("cache_creation_tokens", 0),
                output_tokens=counts.get("output_tokens", 0),
                reasoning_tokens=counts.get("reasoning_tokens", 0),
                known_token_fields=frozenset(counts),
                cache_creation_by_ttl=None
                if ttl is None
                else {"5m": ttl[0], "1h": ttl[1]},
                basis="price_table",
                billing_class="api_key",
                coverage=UsageCoverage(
                    version=1,
                    observation_id=identity,
                    observation_sequence=sequence,
                    observed_at=observed_at,
                    completeness="partial",
                    attribution_gap=False,
                    observation_gap=gap,
                ),
            )
        )

    def snapshot(self, settled: bool) -> tuple[tuple[UsageRow, ...], UsageCoverage]:
        if (
            settled
            and not self._ledger.result_seen
            and not self._ledger.observation_gap
        ):
            self._settle_observations()
        coverage = self._ledger.coverage(settled)
        return self._ledger.rows(), coverage

    def _settle_observations(self) -> None:
        for index, data in enumerate(tuple(self._ledger.open.values())):
            sequence = self._limit * len(_STAGES) + index
            identity = f"{data.message_id}-settled"
            self._ledger.observe(
                UsageData.model_validate(
                    data.model_dump()
                    | {
                        "observation_id": identity,
                        "observation_sequence": sequence,
                        "coverage": UsageCoverage(
                            version=1,
                            observation_id=identity,
                            observation_sequence=sequence,
                            observed_at=data.observed_at,
                            completeness="complete",
                            attribution_gap=False,
                            observation_gap=False,
                        ),
                    }
                )
            )
            self._ledger.close(data.message_id)
