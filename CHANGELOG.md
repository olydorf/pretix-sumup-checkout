# Changelog

All notable changes to `pretix-sumup-checkout` will be documented in this file.

## Unreleased

- Card payments incl. 3D Secure now stay inside the pretix embed widget instead of opening a new tab. Other methods open SumUp's page in a new tab, and the overlay updates once the payment is settled.
- The order page no longer offers "Continue payment" for a payment that failed.
- The payment step of the checkout is skipped when SumUp is the only payment method the customer could choose.
- The payment method name is shown in the customer's language, or as the default if left blank, instead of as raw JSON.
- SumUp's PayPal option is hidden when the event offers PayPal through another payment provider, and the default payment method name no longer mentions PayPal.
- New setting to preselect SumUp when customers can choose between several payment methods.

## 0.1.0 — 2026-12-21

- Initial release.
- SumUp Payment Widget (default) and Hosted Checkout mode on a unified checkout flow.
- Return view, unsigned webhook verification (checked before any outbound API call), and periodic cron reconciliation.
- Full and partial refunds with lock-free `TRANSIT` timeout recovery and manual **Sync with SumUp** control action for dashboard refunds.
- Server-level `pretix.cfg` / `PRETIX_SUMUP_CHECKOUT_*` credential override.
- Live vs. sandbox key/merchant validation, GDPR shredding, accounting matching IDs, and German (`de`, `de_Informal`) + English translations.
