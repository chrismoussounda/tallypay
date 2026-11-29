# Changelog

Versions follow [Semantic Versioning](https://semver.org). Each one has a
[GitHub release](https://github.com/chrismoussounda/tallypay/releases).

## 1.0.0 (2026-11-29)

First release, live at [tallypay.chrismoussounda.com](https://tallypay.chrismoussounda.com).

- Double-entry ledger: every movement adds up to zero, so money is never lost, duplicated or created.
- Payments and refunds against a simulated provider that can fail on purpose, with idempotent requests.
- Signed webhooks (Standard Webhooks), retried with backoff, with replay of failed deliveries.
- Daily reconciliation against the provider's statement, with discrepancies to review.
- Two-person approval: one operator proposes a fix, another approves it.
- A guided public demo in French and English, in light or dark, with no account needed.
