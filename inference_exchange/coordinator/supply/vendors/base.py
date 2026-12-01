"""The vendor transport contract (design §3.2, decision 0011).

A transport turns one upstream call into a sequence of events. It never
touches money: the request lifecycle decides what each event means.

- `Accepted`: the vendor took the call (HTTP 2xx). From here it may bill.
- `Output(text)`: delivered content.
- `Done(usage)`: the call ended normally. `usage` is the vendor's raw usage
  object, or None when the vendor did not send one.
- `Rejected(status, reason)`: a definite failure before acceptance, so the
  vendor did no billable work. Only these allow fallback.
- `Failed(reason)`: anything else. The vendor may have done billable work.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Accepted:
    pass


@dataclass(frozen=True)
class Output:
    text: str


@dataclass(frozen=True)
class Done:
    usage: dict | None


@dataclass(frozen=True)
class Rejected:
    status: int  # HTTP status, or 0 when no connection was made
    reason: str


@dataclass(frozen=True)
class Failed:
    reason: str


Event = Accepted | Output | Done | Rejected | Failed


class Transport(Protocol):
    def run(self, *, model: str, messages: list[dict], max_tokens: int, temperature: float,
            stream: bool) -> AsyncIterator[Event]: ...
