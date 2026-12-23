"""pretix BasePaymentProvider implementation for SumUp Checkout."""

from __future__ import annotations

import hashlib
import logging
from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django import forms
from django.conf import settings as django_settings
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.template.loader import get_template
from django.templatetags.static import static
from django.utils.dateparse import parse_datetime
from django.utils.html import format_html
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from i18nfield.forms import I18nFormField, I18nTextInput
from i18nfield.strings import LazyI18nString
from pretix.base.forms import SECRET_REDACTED, SecretKeySettingsField
from pretix.base.models import Order, OrderPayment, OrderRefund, TaxRule
from pretix.base.payment import BasePaymentProvider, PaymentException
from pretix.base.services.cart import get_fees
from pretix.base.views.redirect import safelink
from pretix.helpers.database import OF_SELF
from pretix.multidomain.urlreverse import eventreverse, eventreverse_absolute
from pretix.presale.views import get_cart, get_cart_invoice_address

from .client import (
    SUPPORTED_CURRENCIES,
    SumUpClient,
    SumUpError,
    to_major_float,
    to_minor,
)
from .sync import reconcile_transit_refund, sum_sumup_refunds, to_decimal

logger = logging.getLogger(__name__)

CHECKOUT_VALIDITY = timedelta(minutes=30)
SECRET_TAG = "plugins:pretix_sumup_checkout:payment"
CONFIG_SECTION = "sumup_checkout"
EXTERNAL_METHODS = {"paypal": "PayPal", "apple_pay": "Apple Pay", "google_pay": "Google Pay"}

SHRED_KEEP_KEYS = (
    "checkout_id",
    "reference",
    "transaction_id",
    "transaction_code",
    "refund_id",
    "amount",
    "currency",
    "sandbox",
)


def _get_server_config(key: str) -> str:
    """Read an optional instance-level setting from pretix.cfg / PRETIX_SUMUP_CHECKOUT_*."""
    cfg = getattr(django_settings, "CONFIG_FILE", None)
    if cfg is None or not cfg.has_section(CONFIG_SECTION):
        return ""
    return (cfg.get(CONFIG_SECTION, key, fallback="") or "").strip()


def _parse_iso_dt(value: Any):
    if not value or not isinstance(value, str):
        return None
    return parse_datetime(value)


def _extract_matching_merchants(memberships: dict[str, Any], *, is_sandbox: bool) -> list[str]:
    """Filter /v0.1/memberships to merchant memberships matching live vs. sandbox mode."""
    codes: list[str] = []
    for item in memberships.get("items") or ():
        if not isinstance(item, dict) or item.get("type") != "merchant":
            continue
        resource = item.get("resource") or {}
        attrs = resource.get("attributes") or {}
        if bool(attrs.get("is_test_account", False)) != is_sandbox:
            continue
        code = attrs.get("merchant_code") or resource.get("id") or item.get("resource_id")
        if code and code not in codes:
            codes.append(str(code))
    return codes


class SumUpCheckout(BasePaymentProvider):
    identifier = "sumup_checkout"
    verbose_name = _("SumUp Checkout")
    abort_pending_allowed = False

    @property
    def public_name(self):
        return str(
            self.settings.get("public_name", as_type=LazyI18nString)
            or _("Card, Apple Pay, Google Pay")
        )

    @property
    def test_mode_message(self):
        if self.has_credentials(sandbox=True):
            return _("SumUp sandbox mode is active for test orders. No real charges will be made.")
        return None

    # ── Credentials & client ──

    def _credential_source(self, *, sandbox: bool) -> str:
        key_name = "sandbox_api_key" if sandbox else "api_key"
        if _get_server_config(key_name):
            return "server"
        if (self.settings.get(key_name) or "").strip():
            return "event"
        return "none"

    def get_credentials(self, *, sandbox: bool) -> tuple[str, str]:
        if sandbox:
            api_key = (
                _get_server_config("sandbox_api_key")
                or (self.settings.get("sandbox_api_key") or "").strip()
            )
            merchant_code = (
                _get_server_config("sandbox_merchant_code")
                or (self.settings.get("sandbox_merchant_code") or "").strip()
            )
        else:
            api_key = _get_server_config("api_key") or (self.settings.get("api_key") or "").strip()
            merchant_code = (
                _get_server_config("merchant_code")
                or (self.settings.get("merchant_code") or "").strip()
            )
        return api_key, merchant_code

    def has_credentials(self, *, sandbox: bool) -> bool:
        api_key, merchant_code = self.get_credentials(sandbox=sandbox)
        return bool(api_key and merchant_code)

    def get_client(self, *, sandbox: bool) -> SumUpClient:
        api_key, _ = self.get_credentials(sandbox=sandbox)
        if not api_key:
            raise PaymentException(_("SumUp API credentials are not configured."))
        return SumUpClient(api_key)

    # ── Settings form & validation ──

    @property
    def settings_form_fields(self):
        live_from_cfg = bool(_get_server_config("api_key"))
        live_code_from_cfg = bool(_get_server_config("merchant_code"))
        sandbox_from_cfg = bool(_get_server_config("sandbox_api_key"))
        sandbox_code_from_cfg = bool(_get_server_config("sandbox_merchant_code"))

        fields: list[tuple[str, forms.Field]] = []

        if not live_from_cfg:
            fields.append(
                (
                    "api_key",
                    SecretKeySettingsField(
                        label=_("Live API key"),
                        required=False,
                        help_text=_("SumUp API key starting with sup_sk_."),
                    ),
                )
            )
        if not live_code_from_cfg:
            fields.append(
                (
                    "merchant_code",
                    forms.CharField(
                        label=_("Live merchant code"),
                        required=False,
                        max_length=32,
                        help_text=_("Leave blank to auto-detect from the API key."),
                    ),
                )
            )
        if not sandbox_from_cfg:
            fields.append(
                (
                    "sandbox_api_key",
                    SecretKeySettingsField(
                        label=_("Sandbox API key"),
                        required=False,
                        help_text=_(
                            "SumUp sandbox API key used for test-mode orders. "
                            "Without sandbox credentials this provider is hidden in test mode."
                        ),
                    ),
                )
            )
        if not sandbox_code_from_cfg:
            fields.append(
                (
                    "sandbox_merchant_code",
                    forms.CharField(
                        label=_("Sandbox merchant code"),
                        required=False,
                        max_length=32,
                        help_text=_("Leave blank to auto-detect from the sandbox API key."),
                    ),
                )
            )

        fields.extend(
            [
                (
                    "mode",
                    forms.ChoiceField(
                        label=_("Checkout mode"),
                        choices=(
                            ("widget", _("Embedded Payment Widget (recommended)")),
                            ("hosted", _("SumUp Hosted Checkout page")),
                        ),
                        initial="widget",
                    ),
                ),
                (
                    "reference_prefix",
                    forms.CharField(
                        label=_("Checkout reference prefix"),
                        required=False,
                        max_length=20,
                        initial="pretix-",
                        help_text=_(
                            "Use a distinct prefix if multiple pretix installations share one "
                            "SumUp account."
                        ),
                    ),
                ),
                (
                    "google_pay_merchant_id",
                    forms.CharField(
                        label=_("Google Pay Merchant ID"),
                        required=False,
                        max_length=18,
                        help_text=_(
                            "Widget mode only (12–18 characters). Leaving this empty keeps strict "
                            "CSP nonces on the payment page; enabling Google Pay adds "
                            "'unsafe-inline' to that page's script/style CSP."
                        ),
                    ),
                ),
                (
                    "public_name",
                    I18nFormField(
                        label=_("Payment method name"),
                        required=False,
                        widget=I18nTextInput,
                        help_text=_(
                            "Label shown to customers during checkout. Leave blank for default."
                        ),
                    ),
                ),
                (
                    "preselect",
                    forms.BooleanField(
                        label=_("Preselect this payment method"),
                        required=False,
                        help_text=_(
                            "By default, pretix preselects nothing if customers can choose between "
                            "several payment methods."
                        ),
                    ),
                ),
            ]
        )

        d = OrderedDict(fields + list(super().settings_form_fields.items()))
        d.move_to_end("_enabled", last=False)
        return d

    def _resolve_form_key(self, data: dict[str, Any], field_name: str, cfg_key: str) -> str:
        from_cfg = _get_server_config(cfg_key)
        if from_cfg:
            return from_cfg
        raw = data.get(field_name)
        if raw == SECRET_REDACTED:
            return (self.settings.get(cfg_key) or "").strip()
        return (raw or "").strip()

    def _validate_credentials(
        self, data: dict[str, Any], *, is_sandbox: bool
    ) -> tuple[bool, dict[str, str]]:
        prefix = f"payment_{self.identifier}_"
        key_cfg = "sandbox_api_key" if is_sandbox else "api_key"
        code_cfg = "sandbox_merchant_code" if is_sandbox else "merchant_code"
        key_field = f"{prefix}{key_cfg}"
        code_field = f"{prefix}{code_cfg}"

        # Hidden server-configured fields are absent from ProviderForm.fields; route errors to
        # NON_FIELD_ERRORS (None) so Django Form.clean() never raises ValueError.
        key_err = key_field if key_field in data else NON_FIELD_ERRORS
        code_err = code_field if code_field in data else NON_FIELD_ERRORS

        api_key = self._resolve_form_key(data, key_field, key_cfg)
        if not api_key:
            return False, {}

        if not api_key.startswith("sup_sk_"):
            raise ValidationError({key_err: _("SumUp API keys must start with 'sup_sk_'.")})

        merchant_code = _get_server_config(code_cfg) or (
            (data.get(code_field) or "").strip()
            if code_field in data
            else (self.settings.get(code_cfg) or "").strip()
        )
        pending_settings: dict[str, str] = {}

        with SumUpClient(api_key) as client:
            try:
                memberships = client.list_memberships()
            except SumUpError as exc:
                if exc.status in (401, 403):
                    raise ValidationError(
                        {key_err: _("SumUp rejected this API key: %(msg)s") % {"msg": exc.message}}
                    ) from exc
                logger.warning("Skipping SumUp validation due to API error: %s", exc)
                return bool(merchant_code), pending_settings

            matching_codes = _extract_matching_merchants(memberships, is_sandbox=is_sandbox)
            mode_label = _("sandbox") if is_sandbox else _("live")

            if not merchant_code:
                if len(matching_codes) == 1:
                    merchant_code = matching_codes[0]
                    if code_field in data:
                        data[code_field] = merchant_code
                    if not _get_server_config(code_cfg):
                        pending_settings[code_cfg] = merchant_code
                elif len(matching_codes) > 1:
                    raise ValidationError(
                        {
                            code_err: _(
                                "Multiple %(mode)s merchants found for this key (%(codes)s). "
                                "Please enter one."
                            )
                            % {"mode": mode_label, "codes": ", ".join(matching_codes)}
                        }
                    )
                else:
                    raise ValidationError(
                        {
                            key_err: _(
                                "No %(mode)s merchant found for this API key. "
                                "Check that you did not swap live and sandbox keys."
                            )
                            % {"mode": mode_label}
                        }
                    )
            elif matching_codes and merchant_code not in matching_codes:
                raise ValidationError(
                    {
                        code_err: _(
                            "Merchant code %(code)s is not a %(mode)s merchant for this key "
                            "(valid: %(valid)s)."
                        )
                        % {
                            "code": merchant_code,
                            "mode": mode_label,
                            "valid": ", ".join(matching_codes),
                        }
                    }
                )

            try:
                merchant = client.get_merchant(merchant_code)
            except SumUpError as exc:
                if exc.status in (401, 403, 404):
                    raise ValidationError(
                        {
                            code_err: _("Could not load SumUp merchant %(code)s: %(msg)s")
                            % {"code": merchant_code, "msg": exc.message}
                        }
                    ) from exc
                logger.warning("Skipping SumUp merchant check due to API error: %s", exc)
                return True, pending_settings

            merchant_is_sandbox = bool(merchant.get("sandbox", False))
            if merchant_is_sandbox != is_sandbox:
                raise ValidationError(
                    {
                        key_err: _(
                            "Key/mode mismatch: expected a %(expected)s merchant, "
                            "but %(code)s is a %(actual)s merchant."
                        )
                        % {
                            "expected": mode_label,
                            "code": merchant_code,
                            "actual": _("sandbox") if merchant_is_sandbox else _("live"),
                        }
                    }
                )

            default_currency = str(merchant.get("default_currency") or "").upper()
            if default_currency and default_currency != self.event.currency.upper():
                raise ValidationError(
                    {
                        code_err: _(
                            "SumUp merchant currency (%(merchant_cur)s) does not match "
                            "event currency (%(event_cur)s)."
                        )
                        % {
                            "merchant_cur": default_currency,
                            "event_cur": self.event.currency,
                        }
                    }
                )

            name_key = "sandbox_merchant_name" if is_sandbox else "merchant_name"
            company = merchant.get("company") or {}
            pending_settings[name_key] = company.get("name") or merchant_code

            # Diagnostics only: fail open on payment-methods query.
            methods_key = "sandbox_cached_methods" if is_sandbox else "cached_methods"
            try:
                pm = client.list_payment_methods(merchant_code)
                ids = [
                    m.get("id")
                    for m in (pm.get("available_payment_methods") or ())
                    if isinstance(m, dict) and m.get("id")
                ]
                pending_settings[methods_key] = ",".join(ids)
            except SumUpError as exc:
                logger.info("Could not fetch SumUp payment methods for %s: %s", merchant_code, exc)

        return True, pending_settings

    def settings_form_clean(self, cleaned_data):
        data = super().settings_form_clean(cleaned_data)

        gpay_field = f"payment_{self.identifier}_google_pay_merchant_id"
        gpay_id = (data.get(gpay_field) or "").strip()
        if gpay_id and not (12 <= len(gpay_id) <= 18):
            raise ValidationError(
                {gpay_field: _("Google Pay Merchant ID must be 12–18 characters long.")}
            )
        if gpay_field in data:
            data[gpay_field] = gpay_id

        if data.get(f"payment_{self.identifier}__enabled"):
            live_ok, live_meta = self._validate_credentials(data, is_sandbox=False)
            sandbox_ok, sandbox_meta = self._validate_credentials(data, is_sandbox=True)
            if not live_ok and not sandbox_ok:
                raise ValidationError(
                    _("Configure at least live or sandbox SumUp credentials before enabling.")
                )
            # Persist metadata only after both live and sandbox checks succeed.
            for k, v in {**live_meta, **sandbox_meta}.items():
                self.settings.set(k, v)

        return data

    def settings_content_render(self, request: HttpRequest) -> str:
        webhook_url = eventreverse_absolute(
            self.event,
            "plugins:pretix_sumup_checkout:webhook",
            kwargs={"payment": 0},
        )
        _api_key, live_code = self.get_credentials(sandbox=False)
        _sbx_key, sandbox_code = self.get_credentials(sandbox=True)
        cached_methods = [m for m in (self.settings.get("cached_methods") or "").split(",") if m]
        sandbox_methods = [
            m for m in (self.settings.get("sandbox_cached_methods") or "").split(",") if m
        ]
        ctx = {
            "live_source": self._credential_source(sandbox=False),
            "sandbox_source": self._credential_source(sandbox=True),
            "live_merchant_code": live_code,
            "live_merchant_name": self.settings.get("merchant_name") or "",
            "sandbox_merchant_code": sandbox_code,
            "sandbox_merchant_name": self.settings.get("sandbox_merchant_name") or "",
            "cached_methods": cached_methods or sandbox_methods,
            "webhook_url": webhook_url,
            "webhook_is_https": webhook_url.startswith("https://"),
            "mode": self.settings.get("mode") or "widget",
        }
        return get_template("pretix_sumup_checkout/settings.html").render(ctx)

    # ── Availability & checkout form ──

    def is_allowed(self, request: HttpRequest, total: Decimal | None = None) -> bool:
        return (
            super().is_allowed(request, total=total)
            and self.event.currency.upper() in SUPPORTED_CURRENCIES
            and self.has_credentials(sandbox=self.event.testmode)
        )

    def is_implicit(self, request: HttpRequest) -> bool:
        """Skip the payment step when SumUp is the customer's only choice."""
        sales_channel = getattr(request, "sales_channel", None)
        if sales_channel is None:
            # Not a shop request: the control payment settings hide implicit providers.
            return False
        if sales_channel.identifier in self.event.settings.payment_choice_postpone_allowed_channels:
            return False

        cart = get_cart(request)
        try:
            fees = get_fees(
                event=self.event,
                request=request,
                invoice_address=get_cart_invoice_address(request),
                payments=None,
                positions=cart,
            )
        except TaxRule.SaleNotAllowed:
            fees = []
        total = sum((p.price for p in cart), Decimal("0")) + sum(f.value for f in fees)
        return not any(
            provider.is_enabled and provider.is_allowed(request, total=total)
            for provider in self.event.get_payment_providers(cached=True).values()
            if provider.identifier != self.identifier
        )

    def order_change_allowed(self, order: Order, request: HttpRequest | None = None) -> bool:
        return (
            super().order_change_allowed(order, request=request)
            and self.event.currency.upper() in SUPPORTED_CURRENCIES
            and self.has_credentials(sandbox=order.testmode)
        )

    def payment_is_valid_session(self, request: HttpRequest) -> bool:
        return True

    def payment_form_render(self, request: HttpRequest, **kwargs) -> str:
        notice = self.checkout_confirm_render(request)
        if not self.settings.get("preselect", as_type=bool):
            return notice
        return format_html(
            '{}<script src="{}" defer></script>',
            notice,
            static("pretix_sumup_checkout/preselect.js"),
        )

    def checkout_confirm_render(self, request: HttpRequest, **kwargs) -> str:
        return str(_("You will complete your payment via SumUp on the next step."))

    # ── Checkout creation & execution ──

    def build_checkout_reference(self, payment: OrderPayment) -> str:
        prefix = (self.settings.get("reference_prefix") or "pretix-").strip()
        head = f"{prefix}{payment.order.code}-P{payment.local_id}-"
        slug_hash = hashlib.sha256(
            f"{self.event.organizer.slug}/{self.event.slug}".encode()
        ).hexdigest()[:6]
        remaining = 64 - len(head) - len(slug_hash) - 1
        slug_part = f"{self.event.slug[:remaining]}-{slug_hash}" if remaining > 0 else slug_hash
        return f"{head}{slug_part}"[:64]

    def _checkout_urls(self, payment: OrderPayment) -> tuple[str, str]:
        secret = payment.order.tagged_secret(SECRET_TAG)
        return_url = eventreverse_absolute(
            self.event,
            "plugins:pretix_sumup_checkout:return",
            kwargs={"order": payment.order.code, "payment": payment.pk, "hash": secret},
        )
        webhook_url = eventreverse_absolute(
            self.event,
            "plugins:pretix_sumup_checkout:webhook",
            kwargs={"payment": payment.pk},
        )
        return return_url, webhook_url

    def _pay_view_url(self, payment: OrderPayment) -> str:
        secret = payment.order.tagged_secret(SECRET_TAG)
        return eventreverse(
            self.event,
            "plugins:pretix_sumup_checkout:pay",
            kwargs={"order": payment.order.code, "payment": payment.pk, "hash": secret},
        )

    @staticmethod
    def _is_iframe_session(request: HttpRequest | None) -> bool:
        return bool(request and request.session.get("iframe_session", False))

    def external_methods(self, *, sandbox: bool) -> dict[str, str]:
        """Enabled methods that can't be paid inside a frame, as ``{method: name}``."""
        key = "sandbox_cached_methods" if sandbox else "cached_methods"
        enabled = set((self.settings.get(key) or "").split(","))
        if self.has_other_paypal():
            enabled.discard("paypal")
        return {method: name for method, name in EXTERNAL_METHODS.items() if method in enabled}

    def has_other_paypal(self) -> bool:
        """Whether the event already offers PayPal through another payment provider."""
        return any(
            "paypal" in identifier and provider.is_enabled
            for identifier, provider in self.event.get_payment_providers(cached=True).items()
        )

    def _fail_creation(self, payment: OrderPayment, log_msg: str) -> None:
        payment.fail(send_mail=False, log_data={"message": log_msg})
        payment.order.log_action(
            "pretix_sumup_checkout.checkout_error",
            data={"payment": payment.full_id, "message": log_msg},
        )

    def execute_payment(self, request: HttpRequest, payment: OrderPayment) -> str:
        sandbox = payment.order.testmode
        _api_key, merchant_code = self.get_credentials(sandbox=sandbox)

        reference = self.build_checkout_reference(payment)
        redirect_url, webhook_url = self._checkout_urls(payment)
        valid_until = (now() + CHECKOUT_VALIDITY).strftime("%Y-%m-%dT%H:%M:%SZ")
        description = f"{self.event.name} – {payment.order.code}"[:128]
        mode = self.settings.get("mode") or "widget"
        embedded = mode == "widget" and self._is_iframe_session(request)

        payload: dict[str, Any] = {
            "checkout_reference": reference,
            "amount": to_major_float(payment.amount, self.event.currency),
            "currency": self.event.currency.upper(),
            "merchant_code": merchant_code,
            "description": description,
            "redirect_url": redirect_url,
            "valid_until": valid_until,
            "hosted_checkout": {"enabled": True},
        }
        if webhook_url.startswith("https://"):
            payload["return_url"] = webhook_url

        with self.get_client(sandbox=sandbox) as client:
            try:
                checkout = client.create_checkout(payload)
            except SumUpError as exc:
                if exc.status == 409 and exc.code == "DUPLICATED_CHECKOUT":
                    checkout = self._recover_duplicate_checkout(client, payment, reference)
                elif exc.status == 403 and exc.code == "checkout_payments_not_allowed":
                    self._fail_creation(
                        payment,
                        "Online payments are not enabled for this SumUp account.",
                    )
                    raise PaymentException(
                        _("We could not start the payment. Please contact the event organizer.")
                    ) from exc
                else:
                    self._fail_creation(
                        payment, f"SumUp error ({exc.status}, {exc.code}): {exc.message}"
                    )
                    raise PaymentException(
                        _("We could not start the payment with SumUp. Please try again.")
                    ) from exc

        checkout_id = checkout.get("id")
        if not checkout_id:
            self._fail_creation(payment, "SumUp did not return a checkout ID.")
            raise PaymentException(
                _("We could not start the payment with SumUp. Please try again.")
            )
        hosted_url = checkout.get("hosted_checkout_url") or ""
        payment.info_data = {
            "checkout_id": checkout_id,
            "reference": reference,
            "mode": mode,
            "embedded": embedded,
            "sandbox": sandbox,
            "valid_until": checkout.get("valid_until") or valid_until,
            "hosted_checkout_url": hosted_url,
            "status": checkout.get("status", "PENDING"),
            "amount": str(payment.amount),
            "currency": self.event.currency.upper(),
        }
        payment.state = OrderPayment.PAYMENT_STATE_PENDING
        payment.save(update_fields=["state", "info"])

        if mode == "hosted":
            if not hosted_url:
                self._fail_creation(payment, "SumUp did not return hosted_checkout_url.")
                raise PaymentException(
                    _("We could not start the payment with SumUp. Please try again.")
                )
            target_url = hosted_url
        else:
            target_url = self._pay_view_url(payment)

        if self._is_iframe_session(request) and not embedded:
            return safelink(target_url, framebreak=True)
        return target_url

    def _recover_duplicate_checkout(
        self, client: SumUpClient, payment: OrderPayment, reference: str
    ) -> dict[str, Any]:
        try:
            existing_list = client.find_checkouts(reference)
        except SumUpError as exc:
            self._fail_creation(payment, f"Duplicate checkout lookup failed: {exc.message}")
            raise PaymentException(
                _("We could not resume the payment with SumUp. Please try again.")
            ) from exc

        for item in existing_list:
            if item.get("status") != "PENDING":
                continue
            amt = to_decimal(item.get("amount"))
            cur = str(item.get("currency") or "").upper()
            valid_dt = _parse_iso_dt(item.get("valid_until"))
            if (
                amt == payment.amount
                and cur == self.event.currency.upper()
                and (valid_dt is None or valid_dt > now())
            ):
                return item

        self._fail_creation(
            payment,
            f"Duplicate checkout reference {reference} cannot be reused.",
        )
        raise PaymentException(_("We could not resume the payment with SumUp. Please try again."))

    def payment_pending_render(self, request: HttpRequest, payment: OrderPayment) -> str:
        info = payment.info_data or {}
        valid_dt = _parse_iso_dt(info.get("valid_until"))
        is_valid = valid_dt is None or valid_dt > now()
        mode = info.get("mode") or self.settings.get("mode") or "widget"

        is_failed = payment.state == OrderPayment.PAYMENT_STATE_FAILED
        continue_url = None
        if is_valid and not is_failed and info.get("checkout_id"):
            if mode == "hosted":
                continue_url = info.get("hosted_checkout_url") or None
            else:
                continue_url = self._pay_view_url(payment)
            if (
                continue_url
                and self._is_iframe_session(request)
                and not (mode == "widget" and info.get("embedded"))
            ):
                continue_url = safelink(continue_url, framebreak=True)

        return get_template("pretix_sumup_checkout/pending.html").render(
            {
                "payment": payment,
                "continue_url": continue_url,
                "is_expired": not is_valid,
                "is_failed": is_failed,
            }
        )

    # ── Cancellation ──

    def cancel_payment(self, payment: OrderPayment) -> None:
        info = payment.info_data or {}
        checkout_id = info.get("checkout_id")
        if checkout_id and payment.state in (
            OrderPayment.PAYMENT_STATE_CREATED,
            OrderPayment.PAYMENT_STATE_PENDING,
        ):
            with self.get_client(sandbox=payment.order.testmode) as client:
                # Pretix wraps cancel_payment() in transaction.atomic(): inspect SumUp without
                # mutating DB state before raising PaymentException so nothing gets rolled back.
                try:
                    checkout = client.get_checkout(checkout_id)
                except SumUpError as exc:
                    raise PaymentException(
                        _(
                            "Could not check SumUp payment status before canceling (%(msg)s). "
                            "Payment was not canceled."
                        )
                        % {"msg": exc.message}
                    ) from exc

                status = checkout.get("status")
                if status == "PAID":
                    raise PaymentException(
                        _(
                            "This payment has already been completed at SumUp. "
                            "Use 'Sync with SumUp' to confirm it."
                        )
                    )

                if status not in ("FAILED", "EXPIRED"):
                    try:
                        client.deactivate_checkout(checkout_id)
                    except SumUpError as exc:
                        if not (exc.status == 409 and exc.code == "CHECKOUT_EXPIRED"):
                            raise PaymentException(
                                _(
                                    "Could not deactivate the SumUp checkout (%(msg)s). "
                                    "Payment was not canceled."
                                )
                                % {"msg": exc.message}
                            ) from exc

        payment.state = OrderPayment.PAYMENT_STATE_CANCELED
        payment.save(update_fields=["state"])

    # ── Refunds ──

    def payment_refund_supported(self, payment: OrderPayment) -> bool:
        return bool((payment.info_data or {}).get("transaction_id"))

    def payment_partial_refund_supported(self, payment: OrderPayment) -> bool:
        return self.payment_refund_supported(payment)

    def execute_refund(self, refund: OrderRefund) -> None:
        if not refund.payment:
            raise PaymentException(_("Refund is not linked to a SumUp payment."))

        sandbox = refund.order.testmode
        _api_key, merchant_code = self.get_credentials(sandbox=sandbox)

        with self.get_client(sandbox=sandbox) as client:
            # Step 1: Acquire short lock, verify no sibling TRANSIT refund, commit TRANSIT.
            with transaction.atomic():
                locked_payment = OrderPayment.objects.select_for_update(of=OF_SELF).get(
                    pk=refund.payment.pk
                )
                locked_refund = OrderRefund.objects.select_for_update(of=OF_SELF).get(pk=refund.pk)
                txn_id = (locked_payment.info_data or {}).get("transaction_id")
                if not txn_id:
                    raise PaymentException(_("SumUp transaction ID is missing on this payment."))
                if locked_refund.state != OrderRefund.REFUND_STATE_CREATED:
                    raise PaymentException(_("Refund is not in created state."))
                if (
                    locked_payment.refunds.filter(state=OrderRefund.REFUND_STATE_TRANSIT)
                    .exclude(pk=locked_refund.pk)
                    .exists()
                ):
                    raise PaymentException(_("Another refund is already in progress."))

                locked_refund.state = OrderRefund.REFUND_STATE_TRANSIT
                locked_refund.save(update_fields=["state"])

            # Step 2: Baseline outside DB transaction.
            try:
                txn_before = client.get_transaction(merchant_code, txn_id)
                before_total, _has_pending = sum_sumup_refunds(txn_before)
            except SumUpError as exc:
                self._mark_refund_failed(refund, exc.code, exc.message)
                raise PaymentException(
                    _("Could not fetch SumUp transaction before refund: %(msg)s")
                    % {"msg": exc.message}
                ) from exc

            # Persist baseline before POST so periodic_task can recover if this process crashes.
            with transaction.atomic():
                locked_refund = OrderRefund.objects.select_for_update(of=OF_SELF).get(pk=refund.pk)
                info = dict(locked_refund.info_data or {})
                info["transaction_id"] = txn_id
                info["refunded_before"] = str(before_total)
                locked_refund.info_data = info
                locked_refund.save(update_fields=["info"])
            refund.refresh_from_db()

            # Step 3: Execute refund outside DB transaction.
            try:
                amount_minor = to_minor(refund.amount, self.event.currency)
            except ValueError as exc:
                self._mark_refund_failed(refund, "invalid_amount", str(exc))
                raise PaymentException(str(exc)) from exc

            try:
                resp = client.refund_payment(merchant_code, txn_id, amount_minor)
            except SumUpError as exc:
                if not exc.is_ambiguous:
                    self._mark_refund_failed(refund, exc.code, exc.message)
                    raise PaymentException(exc.message) from exc

                # Ambiguous (timeout / 5xx): check whether SumUp applied the refund.
                try:
                    outcome = reconcile_transit_refund(refund, client, merchant_code)
                except SumUpError:
                    outcome = "transit"

                refund.refresh_from_db()
                if outcome == "done":
                    return
                if outcome == "failed":
                    raise PaymentException(
                        _("SumUp did not record the refund after a server error.")
                    ) from exc

                logger.warning(
                    "Leaving SumUp refund %s in TRANSIT for periodic recovery after error",
                    refund.full_id,
                )
                refund.order.log_action(
                    "pretix_sumup_checkout.refund_transit",
                    data={"refund": refund.full_id, "error": exc.message},
                )
                return

        # Step 4: 2xx -> record refund details and complete.
        with transaction.atomic():
            locked_refund = OrderRefund.objects.select_for_update(of=OF_SELF).get(pk=refund.pk)
            info = dict(locked_refund.info_data or {})
            info["transaction_id"] = txn_id
            info["amount"] = str(refund.amount)
            if isinstance(resp, dict) and resp.get("id"):
                info["refund_id"] = resp["id"]
            locked_refund.info_data = info
            locked_refund.save(update_fields=["info"])
            locked_refund.done()
        refund.refresh_from_db()

    def _mark_refund_failed(self, refund: OrderRefund, code: str | None, message: str) -> None:
        with transaction.atomic():
            locked = OrderRefund.objects.select_for_update(of=OF_SELF).get(pk=refund.pk)
            info = dict(locked.info_data or {})
            info["error_code"] = code
            info["error"] = message
            locked.info_data = info
            locked.state = OrderRefund.REFUND_STATE_FAILED
            locked.execution_date = now()
            locked.save(update_fields=["state", "execution_date", "info"])
            locked.order.log_action(
                "pretix.event.order.refund.failed",
                data={"local_id": locked.local_id, "provider": locked.provider},
            )
        refund.refresh_from_db()

    # ── Control panel, accounting, GDPR ──

    def payment_control_render(self, request: HttpRequest, payment: OrderPayment) -> str:
        return get_template("pretix_sumup_checkout/control.html").render(
            {
                "payment": payment,
                "payment_info": payment.info_data or {},
                "event": self.event,
            },
            request=request,
        )

    def refund_control_render(self, request: HttpRequest, refund: OrderRefund) -> str:
        return get_template("pretix_sumup_checkout/refund_control.html").render(
            {
                "refund": refund,
                "refund_info": refund.info_data or {},
            },
            request=request,
        )

    def shred_payment_info(self, obj: OrderPayment | OrderRefund) -> None:
        info = obj.info_data or {}
        kept = {k: info[k] for k in SHRED_KEEP_KEYS if k in info}
        kept["_shredded"] = True
        obj.info_data = kept
        obj.save(update_fields=["info"])

    def matching_id(self, payment: OrderPayment) -> str | None:
        info = payment.info_data or {}
        return info.get("transaction_code") or info.get("checkout_id")

    def refund_matching_id(self, refund: OrderRefund) -> str | None:
        info = refund.info_data or {}
        return info.get("refund_id") or info.get("transaction_id")

    def api_payment_details(self, payment: OrderPayment) -> dict[str, Any]:
        info = payment.info_data or {}
        return {
            "checkout_id": info.get("checkout_id"),
            "reference": info.get("reference"),
            "transaction_id": info.get("transaction_id"),
            "transaction_code": info.get("transaction_code"),
            "status": info.get("status"),
            "sandbox": info.get("sandbox"),
        }

    def api_refund_details(self, refund: OrderRefund) -> dict[str, Any]:
        info = refund.info_data or {}
        return {
            "refund_id": info.get("refund_id"),
            "transaction_id": info.get("transaction_id"),
            "amount": info.get("amount"),
        }
