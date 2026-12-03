"""Per-vendor circuit breaker (design §8.8).

Open after `failures` consecutive failures, or at once on a 429 or 503. While
open, the vendor is not eligible. After `cooldown` seconds one probe passes;
its result closes or reopens the breaker.
"""

from __future__ import annotations

import threading
import time


class Breaker:
    def __init__(self, *, failures: int = 5, cooldown: float = 30.0, clock=time.monotonic):
        self.failures = failures
        self.cooldown = cooldown
        self.clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}

    def _s(self, vendor_id: str) -> dict:
        return self._state.setdefault(vendor_id, {"fails": 0, "open_until": 0.0, "probing": False})

    def allow(self, vendor_id: str) -> bool:
        with self._lock:
            s = self._s(vendor_id)
            if s["open_until"] == 0.0:
                return True
            if self.clock() < s["open_until"] or s["probing"]:
                return False
            s["probing"] = True  # one probe after the cooldown
            return True

    def success(self, vendor_id: str) -> None:
        with self._lock:
            self._state[vendor_id] = {"fails": 0, "open_until": 0.0, "probing": False}

    def failure(self, vendor_id: str, *, status: int | None = None) -> None:
        with self._lock:
            s = self._s(vendor_id)
            s["fails"] += 1
            s["probing"] = False
            if status in (429, 503) or s["fails"] >= self.failures or s["open_until"]:
                s["open_until"] = self.clock() + self.cooldown

    def is_half_open(self, vendor_id: str) -> bool:
        """The cooldown is over and the next `allow` would take the probe."""
        with self._lock:
            s = self._s(vendor_id)
            return s["open_until"] != 0.0 and self.clock() >= s["open_until"] and not s["probing"]

    def cancel_probe(self, vendor_id: str) -> None:
        """The probe was taken but no call was made: the next request may probe."""
        with self._lock:
            self._s(vendor_id)["probing"] = False

    def allow_peek(self, vendor_id: str) -> bool:
        """Whether `allow` would pass, without taking the probe."""
        with self._lock:
            s = self._s(vendor_id)
            return s["open_until"] == 0.0 or (self.clock() >= s["open_until"] and not s["probing"])

    def is_open(self, vendor_id: str) -> bool:
        with self._lock:
            s = self._s(vendor_id)
            return s["open_until"] != 0.0 and self.clock() < s["open_until"]
