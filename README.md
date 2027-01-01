# pretix-sumup-checkout

SumUp online payments for [pretix](https://pretix.eu/) using SumUp's embedded **Payment Widget** (default) or **Hosted Checkout** page.

> **Not affiliated with SumUp.** SumUp is a registered trademark of SumUp Inc.

## Features

- **Embedded Payment Widget (default)** and **Hosted Checkout** mode toggle sharing the same checkout flow.
- Cards (incl. 3D Secure), PayPal, Apple Pay, and optional Google Pay.
- Triple confirmation path: browser return redirect, SumUp webhook (`CHECKOUT_STATUS_CHANGED`), and pretix periodic cron poll.
- Full and partial refunds from pretix with crash/timeout recovery (`TRANSIT` state) plus a manual **Sync with SumUp** button for refunds issued in the SumUp dashboard.
- Automatic sandbox credentials for pretix test-mode orders, with live-vs-sandbox key validation on save.
- Optional server-level credential configuration via `pretix.cfg` / environment variables so unscoped SumUp API keys stay out of the pretix database.
- Card payments incl. 3D Secure stay inside the pretix embed widget (see [Embedded shops](#embedded-shops)), GDPR payment shredding, and accounting matching IDs.
- English, German (formal `de`), and German (informal `de_Informal`).

## Requirements

- pretix `>= 2026.9.0`
- Python `>= 3.11`
- A SumUp merchant account with online payments enabled

## Installation

```bash
pip install pretix-sumup-checkout
```

Rebuild static assets and restart pretix (in Docker, add `pretix-sumup-checkout==<version>` to your `Dockerfile` and run `make production`).

Enable **SumUp Checkout** under **Event → Settings → Plugins → Payment providers**, then configure it under **Event → Settings → Payment**.

## Configuration

### Option A: Server-level credentials (`pretix.cfg` / environment variables) — recommended

SumUp API keys are unscoped and carry full merchant permissions. To keep live keys out of Postgres and event clones, configure them in `pretix.cfg`:

```ini
[sumup_checkout]
api_key = sup_sk_live_...
merchant_code = MXXXXXXXX
sandbox_api_key = sup_sk_sandbox_...
sandbox_merchant_code = MYYYYYYYY
```

Or via environment variables (pretix automatically maps `PRETIX_<SECTION>_<KEY>`):

```bash
PRETIX_SUMUP_CHECKOUT_API_KEY=sup_sk_live_...
PRETIX_SUMUP_CHECKOUT_MERCHANT_CODE=MXXXXXXXX
PRETIX_SUMUP_CHECKOUT_SANDBOX_API_KEY=sup_sk_sandbox_...
PRETIX_SUMUP_CHECKOUT_SANDBOX_MERCHANT_CODE=MYYYYYYYY
```

When set at the server level, the corresponding event-level input fields are hidden in the pretix UI.

### Option B: Per-event credentials

Leave `pretix.cfg` unconfigured and paste your SumUp API key (`sup_sk_...`) in **Event → Settings → Payment → SumUp Checkout**. Leave **Merchant code** blank to auto-detect it from the API key.

### Webhooks

Pretix sends a per-payment webhook URL (`return_url`) automatically whenever your pretix `SITE_URL` starts with `https://`. On plain HTTP local dev setups, webhook registration is skipped and pretix's periodic cron task handles confirmation.

## Wallets & CSP (Widget mode)

The Payment Widget page registers a scoped Content-Security-Policy header using a per-request script nonce via pretix's `add_to_response_csp_via_request`; no other pretix pages are modified.

### Apple Pay

1. In SumUp Dashboard → **Settings → For developers → Payment wallets → Apple Pay**, add your pretix domain.
2. Copy SumUp's domain association file into pretix global admin settings → **ApplePay MerchantID Domain Association**. Note that pretix serves one global file per installation (so one domain cannot serve both Stripe and SumUp Apple Pay simultaneously).
3. Verify the domain in SumUp. The widget displays Apple Pay automatically once verified.

To offer Apple Pay in the pretix widget on another website as well:

1. Add that website's domain in SumUp too, host the domain association file on it at `/.well-known/apple-developer-merchantid-domain-association`, and verify it.
2. Add the domain to **Websites with Apple Pay in the pretix widget** in the event's SumUp Checkout settings.

### Google Pay

1. Register your domain in the Google Pay & Wallet Console and request SumUp activation.
2. Paste your 12–18 character Google Pay Merchant ID into the event's **Google Pay Merchant ID** setting.

> **CSP trade-off:** Enabling Google Pay adds `https://pay.google.com`, `https://*.gstatic.com`, and `'unsafe-inline'` to `script-src`/`style-src` on the payment page (pretix drops nonces from directives containing `'unsafe-inline'`). Leave the field blank to keep strict nonced `script-src`.

### Choosing payment methods

**Payment methods in the Payment Widget** limits what the widget offers, for example to leave out PayPal if pretix's own PayPal provider is enabled. If nothing is selected, it offers everything available in your SumUp account. If none of the selected methods is available, SumUp shows the card form.

SumUp's own page (Hosted Checkout, and the button in the overlay) ignores this setting. To remove PayPal there too, turn it off in your SumUp account (or ask SumUp support).

### Embedded shops

In the [pretix widget](https://docs.pretix.eu/guides/widget/) on another website, card payments incl. 3D Secure stay in the overlay, and so do Google Pay and [Apple Pay](#apple-pay) if they're configured. For other payment methods, customers can open SumUp's page in a new tab. Hosted Checkout mode always leaves the overlay.

Framed 3D Secure relies on the undocumented `SumUpCard` option `scaExperienceMode: "iframe"`. Test a 3D Secure payment in the overlay before each release. If it breaks, switch **Checkout mode** to Hosted Checkout.

Apple Pay in the overlay relies on the format of `SumUpCard`'s own request for an Apple Pay session, which `pay.js` changes. Test it on an Apple device before each release. If it breaks, remove the website from the setting.

### Hosted Checkout mode

Switching **Checkout mode** to **SumUp Hosted Checkout page** supports Cards, PayPal, Apple Pay, and Google Pay on SumUp's domain with zero domain verification or CSP changes.

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
uv run ruff format --check .
GH_TOKEN=$(gh auth token) uv run zizmor --persona=auditor .
```

`GH_TOKEN` enables `zizmor`'s online audits (e.g. verifying that each pinned action SHA belongs to the upstream repository, not a fork).

### Releasing

1. Bump `__version__` in `pretix_sumup_checkout/__init__.py` and update `CHANGELOG.md`.
2. Merge the changes into `main`.
3. Push a matching signed tag:

   ```bash
   git tag -s v0.1.0 -m v0.1.0 && git push origin v0.1.0
   ```

4. Wait for the `Release` workflow (`.github/workflows/release.yml`) to build the package and pause for approval.
5. Have a maintainer other than the tag pusher approve the `pypi` environment deployment.

Publishing uses PyPI [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) from the separate `publish` job in `.github/workflows/release.yml` (environment `pypi`), so no API token is stored in the repository.

### Pinned dependencies

Everything CI and the release build execute is pinned, with a minimum release age of 7 days (configured in `.github/dependabot.yml`, in `[tool.uv] exclude-newer` for `uv.lock`, and enforced manually for hand-updated pins) so a compromised upstream release is less likely to land immediately.

| What | Pinned in | Updated |
| --- | --- | --- |
| GitHub Actions | Commit SHAs in `.github/workflows/` | Dependabot (weekly) |
| Dev tools (`ruff`, `zizmor`, `pytest`, `pretix`) | `uv.lock` | Dependabot (weekly) |
| Build dependencies (`setuptools`, `pretix-plugin-build`, `Django`) | `build-constraints.txt` (with hashes) | Dependabot (weekly); see below to regenerate |
| `uv` | `version:` on `setup-uv` in each workflow | Manually (use a version listed in `setup-uv`'s known checksums; `require-checksums` fails the job otherwise) |
| Python | `.python-version` | Manually |
| Runner image | `runs-on` in `.github/workflows/` | Manually |
| CI Postgres image | Digest in `.github/workflows/ci.yml` | Manually |

To regenerate `build-constraints.txt` (keep the requirements list in sync with `[build-system] requires` in `pyproject.toml`):

```bash
printf 'setuptools>=61\npretix-plugin-build\n' | uv pip compile - --universal --generate-hashes --exclude-newer "7 days" -o build-constraints.txt
```

Dependabot updates `build-constraints.txt` under the `uv` group independently of `uv.lock`, so transitive versions (e.g. `asgiref`, `Django`) can differ between the two files; regenerate it with the command above when changing `[build-system] requires` or if `uv build --require-hashes` fails on a missing transitive dependency or hash.

> **Note:** System packages installed via `apt` (`gettext`) are pulled from the Ubuntu archive at run time and are not pinned.

## License

Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
