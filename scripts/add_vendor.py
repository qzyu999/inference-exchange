"""Add or update a hosted vendor and its model routes (decision 0011).

    python scripts/add_vendor.py --database-url URL --vendor deepinfra \\
        --name DeepInfra --base-url https://api.deepinfra.com/v1/openai \\
        --route ie/deepseek-v4.1-flash=deepseek-ai/DeepSeek-V4.1-Flash:0.20:0.60:0.006

A route is MODEL=VENDOR_MODEL:INPUT:OUTPUT[:CACHE], in USD per million tokens.

The key is never passed to this script. Put it in the environment variable
IE_VENDOR_<VENDOR>_KEY (deploy/.env) on the coordinator host.

A new or changed vendor starts unapproved and untested. Run the contract
check with --contract (it makes one small real call per route, under the
vendor cap), then --approve.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from inference_exchange.coordinator.paid.wallet import Wallet  # noqa: E402
from inference_exchange.coordinator.supply.vendors.base import Done, Output  # noqa: E402
from inference_exchange.coordinator.supply.vendors.registry import VendorRegistry  # noqa: E402


def parse_route(text: str) -> dict:
    model, _, rest = text.partition("=")
    parts = rest.split(":")
    if not model or len(parts) not in (3, 4):
        raise SystemExit(f"bad --route {text!r}: use MODEL=VENDOR_MODEL:INPUT:OUTPUT[:CACHE]")
    return {"model": model, "vendor_model": parts[0], "price_input": parts[1], "price_output": parts[2],
            "price_cache": parts[3] if len(parts) == 4 else "0"}


async def contract(reg: VendorRegistry, vendor_id: str) -> bool:
    """One short JSON call and one short stream per route. Usage must come back both times."""
    rows = [v for v in reg.list_vendors() if v["vendor_id"] == vendor_id]
    if not rows or not rows[0]["key_present"]:
        print(f"FAIL: {rows[0]['secret_env'] if rows else vendor_id} is not set")
        return False
    vendor = rows[0]
    from inference_exchange.coordinator.supply.vendors.openai_compatible import OpenAICompatible
    client = OpenAICompatible(base_url=vendor["base_url"], api_key=os.environ[vendor["secret_env"]],
                              timeout_seconds=60)
    ok = True
    for route in vendor["routes"]:
        for stream in (False, True):
            events = [ev async for ev in client.run(model=route["vendor_model"],
                                                    messages=[{"role": "user", "content": "Say OK."}],
                                                    max_tokens=8, temperature=0, stream=stream)]
            done = events[-1] if events else None
            text = "".join(e.text for e in events if isinstance(e, Output))
            good = isinstance(done, Done) and done.usage is not None and \
                isinstance(done.usage.get("completion_tokens"), int)
            print(f"{'PASS' if good else 'FAIL'} {route['model']} stream={stream} "
                  f"usage={done.usage if isinstance(done, Done) else type(done).__name__} text={text[:20]!r}")
            ok = ok and good
    return ok


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--database-url", required=True)
    p.add_argument("--vendor", required=True, help="short ID, e.g. deepinfra")
    p.add_argument("--name")
    p.add_argument("--base-url")
    p.add_argument("--route", action="append", default=[])
    p.add_argument("--contract", action="store_true", help="run the contract check against the real vendor")
    p.add_argument("--approve", action="store_true")
    p.add_argument("--unapprove", action="store_true")
    a = p.parse_args(argv)

    wallet = Wallet(a.database_url)
    reg = VendorRegistry(wallet)
    try:
        if a.base_url:
            reg.upsert_vendor(a.vendor, display_name=a.name or a.vendor, base_url=a.base_url,
                              secret_env=f"IE_VENDOR_{a.vendor.upper().replace('-', '_')}_KEY")
        for r in a.route:
            reg.add_route(a.vendor, **parse_route(r))
        if a.contract:
            if not asyncio.run(contract(reg, a.vendor)):
                return 1
            reg.record_contract_pass(a.vendor)
        if a.approve:
            reg.approve(a.vendor, approved=True)
        if a.unapprove:
            reg.approve(a.vendor, approved=False)
        for v in reg.list_vendors():
            if v["vendor_id"] == a.vendor:
                print(f"{v['vendor_id']}: approved={v['approved']} contract={'yes' if v['contract_passed_at'] else 'no'} "
                      f"key_present={v['key_present']} routes={[r['model'] for r in v['routes']]}")
    finally:
        wallet.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
