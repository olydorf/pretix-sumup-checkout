# Changelog

All notable changes to `pretix-sumup-checkout` will be documented in this file.

## 0.4.0 — 2027-01-01

- New event setting (**Websites with Apple Pay in the pretix widget**) to offer Apple Pay inside the pretix embed widget on listed websites. On those domains, the Apple Pay session is requested for the outer website's domain instead of the shop's (unless Apple Pay is excluded from the Payment Widget payment methods). Empty by default, so existing shops are unchanged; each listed domain must be verified for Apple Pay in SumUp and host the domain association file.

## 0.3.0 — 2026-12-26

- New setting to choose the payment methods in the Payment Widget, for example to leave out PayPal. Leaving out Google Pay also drops its scripts and CSP exceptions, and the overlay fallback banner stays hidden until needed when all selected methods are already framed.

## 0.2.0 — 2026-12-23

- Card payments incl. 3D Secure, and Google Pay if configured, stay inside the pretix embed widget. For other methods, a button opens SumUp's page in a new tab.
- New setting to preselect SumUp among several payment methods.
- Fix the payment method name showing as raw JSON, and "Continue payment" being offered for failed payments. The default name is now "Card payment with SumUp".

## 0.1.0 — 2026-12-21

- Initial release.
- SumUp Payment Widget (default) and Hosted Checkout mode on a unified checkout flow.
- Return view, unsigned webhook verification (checked before any outbound API call), and periodic cron reconciliation.
- Full and partial refunds with lock-free `TRANSIT` timeout recovery and manual **Sync with SumUp** control action for dashboard refunds.
- Server-level `pretix.cfg` / `PRETIX_SUMUP_CHECKOUT_*` credential override.
- Live vs. sandbox key/merchant validation, GDPR shredding, accounting matching IDs, and German (`de`, `de_Informal`) + English translations.
