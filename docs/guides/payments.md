# Payments: operator guide

IE takes payments through Stripe Checkout (decision 0010). Customers buy prepaid credit in USD. They can refund unused paid credit to the card that paid for it.

## Modes

- Test mode uses Stripe test keys (`sk_test_...`). The coordinator refuses to start in test mode with a live key.
- Live mode is not on. The release gate in #297 needs the owner's approval first.

## Configure

Put these in `deploy/.env` on the coordinator host. Do not commit them.

| Variable | Value |
|---|---|
| `IE_DATABASE_URL` | The PostgreSQL connection URL. Payments need PostgreSQL. |
| `IE_STRIPE_SECRET_KEY` | The Stripe secret key, `sk_test_...` in test mode. |
| `IE_STRIPE_WEBHOOK_SECRET` | The signing secret of the Stripe webhook endpoint, `whsec_...`. |
| `IE_PUBLIC_URL` | The public origin. Checkout returns the customer to `<IE_PUBLIC_URL>/billing`. |

In the Stripe dashboard, add a webhook endpoint at `https://<host>/v1/billing/webhooks/stripe`. Send these events:

- `checkout.session.completed`
- `checkout.session.async_payment_succeeded`
- `checkout.session.expired`
- `checkout.session.async_payment_failed`
- `charge.dispute.created`
- `charge.dispute.closed`

## API

All amounts are integer micro-USD and must be whole cents (1 cent = 10,000 micro-USD).

| Route | Who | Purpose |
|---|---|---|
| `POST /v1/billing/checkout` `{"amount_micro": 5000000}` | Account | Creates a Checkout session. The response has `checkout_url`. |
| `POST /v1/billing/webhooks/stripe` | Stripe | Receives events. The Stripe signature authenticates them. |
| `GET /v1/billing/orders` | Account | Lists the caller's payments and their status. |
| `POST /v1/billing/refunds` `{"amount_micro": 3000000}` | Account | Refunds unused paid credit. |
| `GET /v1/billing/refunds/{id}` | Account | Shows a refund's status. Only the owner can see it. |

## What the system guarantees

| Event | Result |
|---|---|
| A webhook with a bad signature, or one older than 5 minutes | HTTP 400. Nothing is stored. |
| The same event delivered again | Stored once. No second credit. |
| Two events for one payment | One credit. |
| An amount or currency that does not match the order | Not credited. The order becomes `needs_review`. |
| A payment for an order IE did not create | Not credited. The event becomes `needs_review`. |
| A refund request | Holds unused paid credit at once and queues one refund per payment. Sponsored credit and held credit are never refunded. |
| Stripe accepts a refund but the reply is lost | The retry finds the refund by IE's refund ID before it creates one. The customer gets one refund, even after Stripe's 24-hour idempotency window. |
| Stripe is down | The refund stays queued and retries with backoff. After 10 failed attempts the row becomes `stuck` for an operator. |
| A dispute on credit that is not spent | The disputed amount is held. If IE wins, it is released. If IE loses, it leaves the account. |
| A dispute on credit that is already spent | The account has a shortfall. Paid requests and refunds stop for that account only, with HTTP 402 `account_blocked`. An operator resolves it. |

## Operator checks

- `rail_events` rows with status `needs_review` are payments that IE did not credit. Compare each one with the Stripe dashboard before you decide.
- `outbox` rows with status `stuck` are refunds that did not complete. Look up the refund in Stripe by the `ie_refund_id` metadata before you requeue a row. A requeued row looks up the refund first, so it cannot refund twice.
- `disputes` rows with status `lost` and `shortfall_micro > 0` are IE losses. The account stays blocked until an operator decides.
