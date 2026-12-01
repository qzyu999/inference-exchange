"""Vendor selection for one request (decision 0011, ROUTE-009, D4).

A vendor offer becomes a `Candidate(supply="vendor", trust=open)` and goes
through the same pure policy as providers. So consent, the trust minimum, the
price ceiling and capacity are enforced by `policy.eligible`, not here.
"""

from __future__ import annotations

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

    def _order(self, request) -> Order:
        return Order(model=request.model, preference=request.ocip_preference,
                     max_price=request.ocip_max_price,
                     min_trust=TRUST_LEVELS.index(request.ocip_min_confidence),
                     hosted_consent=bool(getattr(request, "ocip_allow_external", False)))

    def _candidates(self, offers) -> list[Candidate]:
        return [Candidate(provider_id=o.vendor_id, models=frozenset({o.model}),
                          price_output=float(o.rates.output), trust=0, slots=o.max_concurrent,
                          supply="vendor") for o in offers if self.breaker.allow_peek(o.vendor_id)]

    def choose(self, request):
        """The best eligible vendor offer, or None. Takes the breaker's probe slot."""
        offers = {o.vendor_id: o for o in self.registry.offers() if o.model == request.model}
        chosen = policy.choose(self._order(request), self._candidates(offers.values()))
        if chosen is None or not self.breaker.allow(chosen.provider_id):
            return None
        return offers[chosen.provider_id]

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
