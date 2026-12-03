"""Vendors as configuration (decision 0011). A vendor is a row; a transport is code.

A route is offered only when its vendor is approved, has passed the contract
suite, and its key is present in the environment variable the row names. The
key itself is never stored, logged or returned.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

from ...paid.model import Rates
from .openai_compatible import OpenAICompatible

TRANSPORTS = {"openai_compatible": OpenAICompatible}


@dataclass(frozen=True)
class VendorOffer:
    vendor_id: str
    display_name: str
    model: str          # IE model ID: exact checkpoint, revision and precision
    vendor_model: str   # the vendor's ID for that model
    precision: str
    rates: Rates
    transport: str
    base_url: str
    secret_env: str
    max_concurrent: int
    timeout_seconds: float

    def client(self):
        """A transport for one call. Reads the key from the environment at call time."""
        return TRANSPORTS[self.transport](base_url=self.base_url, api_key=os.environ[self.secret_env],
                                          timeout_seconds=self.timeout_seconds)


class VendorRegistry:
    def __init__(self, wallet):
        self.w = wallet

    def _q(self, sql, params=()):
        return self.w._conn.execute(sql, params)

    def upsert_vendor(self, vendor_id: str, *, display_name: str, base_url: str, secret_env: str,
                      transport: str = "openai_compatible", max_concurrent: int = 4,
                      timeout_seconds: float = 120.0) -> None:
        with self.w._tx():
            self._q("""INSERT INTO vendors (vendor_id, display_name, transport, base_url, secret_env,
                                            max_concurrent, timeout_seconds, created_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (vendor_id) DO UPDATE SET display_name = EXCLUDED.display_name,
                         transport = EXCLUDED.transport, base_url = EXCLUDED.base_url,
                         secret_env = EXCLUDED.secret_env, max_concurrent = EXCLUDED.max_concurrent,
                         timeout_seconds = EXCLUDED.timeout_seconds,
                         approved = FALSE, contract_passed_at = NULL""",
                    (vendor_id, display_name, transport, base_url, secret_env, max_concurrent,
                     timeout_seconds, time.time()))

    def add_route(self, vendor_id: str, *, model: str, vendor_model: str, price_input: str,
                  price_output: str, price_cache: str = "0", precision: str = "") -> None:
        from inference_exchange.shared.money import has_price_precision
        for price in (price_input, price_output, price_cache):
            if not has_price_precision(price) or float(price) < 0:
                raise ValueError(f"invalid price {price!r}")
        with self.w._tx():
            changed = self._q("""INSERT INTO vendor_routes (vendor_id, model, vendor_model, precision,
                                                  price_input, price_output, price_cache)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (vendor_id, model) DO UPDATE SET vendor_model = EXCLUDED.vendor_model,
                         precision = EXCLUDED.precision, price_input = EXCLUDED.price_input,
                         price_output = EXCLUDED.price_output, price_cache = EXCLUDED.price_cache
                       WHERE (vendor_routes.vendor_model, vendor_routes.precision, vendor_routes.price_input,
                              vendor_routes.price_output, vendor_routes.price_cache)
                         IS DISTINCT FROM (EXCLUDED.vendor_model, EXCLUDED.precision, EXCLUDED.price_input,
                                           EXCLUDED.price_output, EXCLUDED.price_cache)""",
                              (vendor_id, model, vendor_model, precision, price_input, price_output,
                               price_cache)).rowcount
            if changed:
                # A new or changed route has not passed the contract suite: withdraw the
                # vendor until an operator approves it and the suite passes again.
                self._q("UPDATE vendors SET approved = FALSE, contract_passed_at = NULL WHERE vendor_id = %s",
                        (vendor_id,))

    def approve(self, vendor_id: str, *, approved: bool) -> None:
        with self.w._tx():
            self._q("UPDATE vendors SET approved = %s WHERE vendor_id = %s", (approved, vendor_id))

    def record_contract_pass(self, vendor_id: str) -> None:
        with self.w._tx():
            self._q("UPDATE vendors SET contract_passed_at = %s WHERE vendor_id = %s", (time.time(), vendor_id))

    def set_route_enabled(self, vendor_id: str, model: str, enabled: bool) -> None:
        with self.w._tx():
            self._q("UPDATE vendor_routes SET enabled = %s WHERE vendor_id = %s AND model = %s",
                    (enabled, vendor_id, model))

    def offers(self) -> list[VendorOffer]:
        with self.w._tx():
            rows = self._q("""SELECT v.*, r.model, r.vendor_model, r.precision,
                                     r.price_input, r.price_output, r.price_cache
                              FROM vendors v JOIN vendor_routes r ON r.vendor_id = v.vendor_id
                              WHERE v.approved AND v.contract_passed_at IS NOT NULL AND r.enabled
                              ORDER BY v.vendor_id, r.model""").fetchall()
        return [VendorOffer(
            vendor_id=r["vendor_id"], display_name=r["display_name"], model=r["model"],
            vendor_model=r["vendor_model"], precision=r["precision"],
            rates=Rates(input=r["price_input"], output=r["price_output"], cache=r["price_cache"]),
            transport=r["transport"], base_url=r["base_url"], secret_env=r["secret_env"],
            max_concurrent=r["max_concurrent"], timeout_seconds=r["timeout_seconds"],
        ) for r in rows if os.environ.get(r["secret_env"])]

    def list_vendors(self) -> list[dict]:
        """Admin view. The key's presence is a boolean; its value never leaves the process."""
        with self.w._tx():
            rows = self._q("SELECT * FROM vendors ORDER BY vendor_id").fetchall()
            routes = self._q("SELECT * FROM vendor_routes ORDER BY vendor_id, model").fetchall()
        return [{**dict(r), "key_present": bool(os.environ.get(r["secret_env"])),
                 "routes": [dict(x) for x in routes if x["vendor_id"] == r["vendor_id"]]} for r in rows]
