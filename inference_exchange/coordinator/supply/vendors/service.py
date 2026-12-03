"""Vendor selection for one request (decision 0011, ROUTE-009, D4).

A vendor offer becomes a `Candidate(supply="vendor", trust=open)` and goes
through the same pure policy as providers. So consent, the trust minimum, the
price ceiling and capacity are enforced by `policy.eligible`, not here.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from ...paid import policy
from ...paid.limits import Limits
from ...paid.model import Candidate, Order
from .breaker import Breaker
from .registry import VendorRegistry

TRUST_LEVELS = ("open", "contained", "hardened", "confidential")


class VendorService:
    def __init__(self, wallet, *, breaker: Breaker | None = None):
        self.registry = VendorRegistry(wallet)
        self.limits = Limits(wallet)
        self.breaker = breaker or Breaker()
        # Calls in flight per vendor in this process. Bounded by the vendor's max_concurrent.
        self._in_flight: dict[str, int] = {}
        self._lock = threading.Lock()

    def _order(self, request) -> Order:
        return Order(model=request.model, preference=request.ocip_preference,
                     max_price=request.ocip_max_price,
                     min_trust=TRUST_LEVELS.index(request.ocip_min_confidence),
                     hosted_consent=bool(getattr(request, "ocip_allow_external", False)))

    def _candidates(self, offers) -> list[Candidate]:
        return [Candidate(provider_id=o.vendor_id, models=frozenset({o.model}),
                          price_output=float(o.rates.output), trust=0, slots=o.max_concurrent,
                          used=self._in_flight.get(o.vendor_id, 0), supply="vendor")
                for o in offers if self.breaker.allow_peek(o.vendor_id)]

    def choose(self, request) -> "Lease | None":
        """The best eligible vendor offer with one of its slots, or None.

        The caller must `release()` the lease when the request ends, and
        `cancel_probe()` too if no call was dispatched.
        """
        offers = {o.vendor_id: o for o in self.registry.offers() if o.model == request.model}
        with self._lock:  # choose and take the slot in one step, so two requests cannot share it
            chosen = policy.choose(self._order(request), self._candidates(offers.values()))
            if chosen is None:
                return None
            probe = self.breaker.is_half_open(chosen.provider_id)
            if not self.breaker.allow(chosen.provider_id):
                return None
            self._in_flight[chosen.provider_id] = self._in_flight.get(chosen.provider_id, 0) + 1
        return Lease(offers[chosen.provider_id], self, probe)

    def _release(self, vendor_id: str) -> None:
        with self._lock:
            self._in_flight[vendor_id] = max(0, self._in_flight.get(vendor_id, 0) - 1)

    def in_flight(self, vendor_id: str) -> int:
        return self._in_flight.get(vendor_id, 0)

    def consent_hint(self, request) -> str | None:
        """A vendor could serve this request if the caller consented. Say so (ROUTE-010)."""
        if getattr(request, "ocip_allow_external", False):
            return None
        consenting = Order(**{**self._order(request).__dict__, "hosted_consent": True})
        offers = [o for o in self.registry.offers() if o.model == request.model]
        if policy.choose(consenting, self._candidates(offers)) is None:
            return None
        return ("No IE provider is available for this model. A hosted vendor can serve it: set "
                "ocip_allow_external to true to allow it. Hosted vendors are external and unattested "
                "(trust 'open'), and they see the request in plaintext.")


@dataclass
class Lease:
    """One vendor slot taken by `choose`. Released exactly once."""
    offer: object
    service: VendorService
    probe: bool  # this request carries the breaker's half-open probe
    released: bool = False

    def __getattr__(self, name):  # read the offer's fields through the lease
        return getattr(self.offer, name)

    def release(self) -> None:
        if not self.released:
            self.released = True
            self.service._release(self.offer.vendor_id)

    def cancel_probe(self) -> None:
        """No call was dispatched: give the probe back, so the vendor is not stuck half-open."""
        if self.probe:
            self.probe = False
            self.service.breaker.cancel_probe(self.offer.vendor_id)
