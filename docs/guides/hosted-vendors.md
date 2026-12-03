# Hosted vendors: operator guide

A hosted vendor is a company with an OpenAI-compatible inference API, such as DeepInfra. IE calls the vendor with an IE-owned key and charges the customer through the IE ledger (decisions 0011 and 0012).

## Requirements

- The coordinator runs on PostgreSQL (`IE_DATABASE_URL` is set). Hosted vendors are not available on SQLite.
- You have a vendor account with a spend limit set in the vendor console.
- The commercial and data-processing terms for the vendor are confirmed (#292, #320).

## Add a vendor

1. Put the key in `deploy/.env` on the coordinator host. Do not commit it. The variable name is `IE_VENDOR_<ID>_KEY`, for example `IE_VENDOR_DEEPINFRA_KEY`.
2. Add the vendor and its routes. Each route maps an IE model ID to the vendor's model ID. Prices are USD per million tokens, with at most six decimal places.

   ```
   python scripts/add_vendor.py --database-url "$IE_DATABASE_URL" --vendor deepinfra \
       --name DeepInfra --base-url https://api.deepinfra.com/v1/openai \
       --route ie/deepseek-v4.1-flash=deepseek-ai/DeepSeek-V4.1-Flash:0.20:0.60:0.006
   ```

   The vendor starts unapproved. A change to an existing vendor also makes it unapproved. A new route or a changed route also makes the vendor unapproved and clears its contract result. Run steps 3 and 4 again after each route change.
3. Run the contract check. It makes one JSON call and one streaming call per route, with `max_tokens=8`. Each call must return usage.

   ```
   python scripts/add_vendor.py --database-url "$IE_DATABASE_URL" --vendor deepinfra --contract
   ```

4. Approve the vendor.

   ```
   python scripts/add_vendor.py --database-url "$IE_DATABASE_URL" --vendor deepinfra --approve
   ```

5. Restart the coordinator if the key was added after it started.

`GET /v1/admin/vendors` shows each vendor, its routes, whether its key is present and whether its breaker is open. It never shows the key.

## How a customer uses a vendor

A vendor serves a request only when no IE provider can, and only when the request sends `"ocip_allow_external": true`. A vendor counts as trust `open`. A request with a higher `ocip_min_confidence` never reaches a vendor. The response has `X-OCIP-Route: vendor:<id>` and `X-OCIP-Trust-Level: external`.

## Limits

`GET /v1/admin/limits` and `POST /v1/admin/limits` read and change limits. Each change writes an audit row. Values are integer micro-USD.

| Limit | Default | Meaning |
|---|---|---|
| `vendor_daily_micro` | 10,000,000 ($10) | What IE may owe one vendor in a UTC day. A call in flight counts at its full hold. |
| `account_balance_micro` | 20,000,000 ($20) | The most paid credit one account may hold. |
| `absorbed_daily_micro` | 5,000,000 ($5) | Cost IE takes on without a charge, across the platform. |

Example:

```
curl -X POST https://<host>/v1/admin/limits -H 'content-type: application/json' \
    -d '{"name": "vendor_daily_micro", "value_micro": 25000000}'
```

## Failures

| Vendor result | Customer | IE |
|---|---|---|
| 4xx before acceptance (for example 401 or 429) | Not charged | No cost. The breaker opens on 429 and 503. |
| Timeout, 5xx, broken stream, no usage or invalid usage | Not charged | A reconciliation item records the possible vendor cost. |
| Success | Charged the vendor usage at the route's rates, capped at the hold | None |

IE never sends the same call to a vendor twice. After 5 failures in a row, or after one 429 or 503, the vendor is not used for 30 seconds. Then one probe request is allowed.
