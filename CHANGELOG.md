# Changelog

Versions follow [Semantic Versioning](https://semver.org). Each one has a
[GitHub release](https://github.com/chrismoussounda/tallypay/releases).

## 2.0.0 (2026-12-21)

Breaking for API callers: `phone` is now required and six scenarios are gone (below).

- Payments go to MTN Mobile Money or Airtel Money, picked from the payer's phone, which is now
  required. The payer approves on their phone. The simulated provider is gone.
- Refunds and returned money go back through the payer's operator.
- Reconciliation looks up each payment's status at its operator.
- Scenarios are the faults an operator can play: `decline`, `silent`, `late_success`,
  `wrong_amount`, `moved_twice` and `not_in_statement` are gone.
- The guided demo starts with a discrepancy already found.
- The guide bar names the demo, and every page sits in the same centred frame.
- The write-up is now "How I built it" and describes the MTN and Airtel sandbox.

## 1.0.0 (2026-11-29)

First release, live at [tallypay.chrismoussounda.com](https://tallypay.chrismoussounda.com).

- Double-entry ledger: every movement adds up to zero, so money is never lost, duplicated or created.
- Payments and refunds against a simulated provider that can fail on purpose, with idempotent requests.
- Signed webhooks (Standard Webhooks), retried with backoff, with replay of failed deliveries.
- Daily reconciliation against the provider's statement, with discrepancies to review.
- Two-person approval: one operator proposes a fix, another approves it.
- A guided public demo in French and English, in light or dark, with no account needed.
