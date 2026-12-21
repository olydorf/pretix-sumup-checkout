# Changelog

All notable changes to `pretix-sumup-checkout` will be documented in this file.

## 0.1.0 — 2026-12-21

- Initial release.
- SumUp Payment Widget (default) and Hosted Checkout mode on a unified checkout flow.
- Return view, unsigned webhook verification (checked before any outbound API call), and periodic cron reconciliation.
- Full and partial refunds with lock-free `TRANSIT` timeout recovery and manual **Sync with SumUp** control action for dashboard refunds.
- Server-level `pretix.cfg` / `PRETIX_SUMUP_CHECKOUT_*` credential override.
- Live vs. sandbox key/merchant validation, GDPR shredding, accounting matching IDs, and German (`de`, `de_Informal`) + English translations.
