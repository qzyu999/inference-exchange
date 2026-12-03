# 0012: IE-owned vendor credentials for resold hosted inference

- Status: Proposed. The owner must approve it, with the principle change below.
- Date: 2026-12-01
- Principles: P1, P5, P7
- Narrows: [0003](0003-byok-in-client.md). Decision 0003 still applies to a user's own key.

## Context

Decision 0003 and principle P5 say the coordinator does not hold keys for external providers and is not in the payment path. They describe bring-your-own-key routing (#67): the SDK calls the external provider directly with the user's key.

The paid pilot (#292, #297) is a different product. IE buys inference from a hosted vendor with an IE-owned account, pays the vendor's invoice, and charges the customer through the IE ledger (decision 0011). To do this, the coordinator must call the vendor with an IE key and see the request in plaintext.

## Decision

Keep both paths, with separate rules.

| | User key (0003, #67) | IE vendor key (this decision, #292) |
|---|---|---|
| Whose key | The user's | IE's |
| Where the key is | The user's client only | The coordinator's environment (`deploy/.env`), named by `vendors.secret_env` |
| Who pays the vendor | The user | IE, recovered through the ledger |
| Coordinator sees plaintext | No | Yes |
| Trust label | external | external; never above `open` (D4) |

Rules for IE vendor keys:

- The database stores the name of the environment variable, never the key. A `CHECK` constraint limits the name to `IE_VENDOR_*_KEY`.
- The key is read when a call is made. It is never logged, traced, returned by an API, or included in a repr or an error.
- A vendor route serves a request only when the caller sends `ocip_allow_external: true` (ROUTE-009). The response names the route in `X-OCIP-Route` and the trust in `X-OCIP-Trust-Level: external`.
- The coordinator never accepts or stores a user's own vendor key. That stays under 0003.

## Principle change for owner approval

P5 changes to:

> Users keep their own keys for external providers. The coordinator must not store or receive a user's key. IE-owned vendor credentials (decision 0012) are deployment secrets. They are kept out of the database, logs and responses.

## Consequences

- The paid pilot can serve a hosted model through the normal API.
- The coordinator becomes part of the trust boundary for vendor traffic. The threat model in #292 applies.
- Commercial and data-processing terms for each vendor must be confirmed before customer traffic (#292, #320).
