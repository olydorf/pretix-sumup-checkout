"""HTTP views for Payment Widget, return redirect, webhook, and organizer sync."""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any

from django.contrib import messages
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.utils.timezone import now
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from pretix.base.middleware import add_to_response_csp_via_request
from pretix.base.models import Order, OrderPayment, OrderRefund
from pretix.base.payment import PaymentException
from pretix.control.permissions import EventPermissionRequiredMixin
from pretix.multidomain.urlreverse import eventreverse

from .client import SumUpError
from .provider import SECRET_TAG, SumUpCheckout
from .sync import reconcile_transit_refund, sync_external_refunds, sync_payment

logger = logging.getLogger(__name__)

SUMUP_LOCALE_MAP = {
    "de": "de-DE",
    "de-informal": "de-DE",
    "en": "en-GB",
    "fr": "fr-FR",
    "es": "es-ES",
    "it": "it-IT",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "pt": "pt-PT",
}


def _sumup_locale() -> str:
    lang = (get_language() or "en").lower()
    if lang in SUMUP_LOCALE_MAP:
        return SUMUP_LOCALE_MAP[lang]
    base = lang.split("-")[0]
    return SUMUP_LOCALE_MAP.get(base, "en-GB")


def _get_verified_payment(
    request: HttpRequest, order_code: str, payment_pk: int, secret_hash: str
) -> tuple[Order, OrderPayment]:
    try:
        order = request.event.orders.get_with_secret_check(
            code=order_code,
            received_secret=secret_hash,
            tag=SECRET_TAG,
        )
    except Order.DoesNotExist as exc:
        raise Http404("Order not found.") from exc

    try:
        payment = order.payments.get(pk=payment_pk, provider=SumUpCheckout.identifier)
    except OrderPayment.DoesNotExist as exc:
        raise Http404("Payment not found.") from exc

    return order, payment


def _order_url(request: HttpRequest, order: Order, *, paid: bool = False) -> str:
    url = eventreverse(
        request.event,
        "presale:event.order",
        kwargs={"order": order.code, "secret": order.secret},
    )
    if paid:
        return f"{url}?paid=yes"
    return url


def _build_widget_csp(nonce: str, *, enable_google_pay: bool) -> dict[str, list[str]]:
    csps: dict[str, list[str]] = {
        "script-src": [f"'nonce-{nonce}'", "https://*.sumup.com"],
        "style-src": [f"'nonce-{nonce}'", "https://*.sumup.com"],
        "frame-src": ["*"],
        "img-src": ["https://*.sumup.com", "data:"],
        "connect-src": ["https://*.sumup.com"],
        "font-src": ["https://*.sumup.com", "data:"],
    }
    if enable_google_pay:
        csps["script-src"].extend(
            ["https://pay.google.com", "https://*.gstatic.com", "'unsafe-inline'"]
        )
        csps["style-src"].extend(["https://*.gstatic.com", "'unsafe-inline'"])
        csps["frame-src"].append("https://pay.google.com")
        csps["img-src"].extend(
            ["https://pay.google.com", "https://*.gstatic.com", "https://*.googleusercontent.com"]
        )
        csps["connect-src"].append("https://pay.google.com")
    return csps


@method_decorator(xframe_options_exempt, name="dispatch")
class PayView(View):
    def get(
        self, request: HttpRequest, order: str, payment: str, hash: str, **kwargs
    ) -> HttpResponse:
        order_obj, payment_obj = _get_verified_payment(request, order, int(payment), hash)

        if payment_obj.state not in (
            OrderPayment.PAYMENT_STATE_CREATED,
            OrderPayment.PAYMENT_STATE_PENDING,
        ):
            return redirect(_order_url(request, order_obj))

        info = payment_obj.info_data or {}
        valid_until = parse_datetime(info["valid_until"]) if info.get("valid_until") else None
        if valid_until is not None and valid_until <= now():
            try:
                sync_payment(payment_obj)
            except SumUpError as exc:
                logger.warning(
                    "Sync on expired PayView failed for %s: %s", payment_obj.full_id, exc
                )
            order_obj.refresh_from_db()
            if payment_obj.state not in (
                OrderPayment.PAYMENT_STATE_CREATED,
                OrderPayment.PAYMENT_STATE_PENDING,
            ):
                return redirect(
                    _order_url(request, order_obj, paid=order_obj.status == Order.STATUS_PAID)
                )
            return render(
                request,
                "pretix_sumup_checkout/pay.html",
                {
                    "event": request.event,
                    "order": order_obj,
                    "payment": payment_obj,
                    "expired": True,
                    "order_url": _order_url(request, order_obj),
                },
            )

        provider = payment_obj.payment_provider
        methods = provider.settings.get("payment_methods", as_type=list)
        gpay_id = (provider.settings.get("google_pay_merchant_id") or "").strip()
        apple_pay_domains = (provider.settings.get("apple_pay_domains") or "").split()
        if methods and "google_pay" not in methods:
            gpay_id = ""
        if methods and "apple_pay" not in methods:
            apple_pay_domains = []
        nonce = secrets.token_urlsafe(16)
        add_to_response_csp_via_request(
            request, _build_widget_csp(nonce, enable_google_pay=bool(gpay_id))
        )

        return_url = eventreverse(
            request.event,
            "plugins:pretix_sumup_checkout:return",
            kwargs={"order": order_obj.code, "payment": payment_obj.pk, "hash": hash},
        )
        sumup_config: dict[str, Any] = {
            "checkoutId": info.get("checkout_id", ""),
            "locale": _sumup_locale(),
            "email": order_obj.email or "",
            "nonce": nonce,
            "returnUrl": return_url,
            "hostedUrl": info.get("hosted_checkout_url") or "",
        }
        if methods:
            sumup_config["paymentMethods"] = methods
        if gpay_id:
            sumup_config["googlePay"] = {
                "merchantId": gpay_id,
                "merchantName": str(request.event.name),
            }
        if apple_pay_domains:
            sumup_config["applePayDomains"] = apple_pay_domains

        return render(
            request,
            "pretix_sumup_checkout/pay.html",
            {
                "event": request.event,
                "order": order_obj,
                "payment": payment_obj,
                "expired": False,
                "order_url": _order_url(request, order_obj),
                "return_url": return_url,
                "hosted_url": info.get("hosted_checkout_url") or "",
                "sumup_config": sumup_config,
                "csp_nonce": nonce,
            },
        )


@method_decorator(xframe_options_exempt, name="dispatch")
class ReturnView(View):
    def get(
        self, request: HttpRequest, order: str, payment: str, hash: str, **kwargs
    ) -> HttpResponse:
        order_obj, payment_obj = _get_verified_payment(request, order, int(payment), hash)

        try:
            sync_payment(payment_obj)
        except SumUpError as exc:
            logger.warning("ReturnView sync failed for %s: %s", payment_obj.full_id, exc)
            messages.info(
                request,
                _(
                    "We are checking your payment. You will receive an email as soon as it is "
                    "confirmed."
                ),
            )

        order_obj.refresh_from_db()
        return redirect(_order_url(request, order_obj, paid=order_obj.status == Order.STATUS_PAID))


@csrf_exempt
@require_POST
def webhook(request: HttpRequest, payment: str, **kwargs) -> HttpResponse:
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return HttpResponse(status=400)

    if not isinstance(payload, dict):
        return HttpResponse(status=400)

    if payload.get("event_type") != "CHECKOUT_STATUS_CHANGED":
        return HttpResponse(status=204)

    checkout_id = payload.get("id")
    if not checkout_id:
        return HttpResponse(status=204)

    try:
        payment_obj = OrderPayment.objects.select_related("order", "order__event").get(
            pk=int(payment),
            order__event=request.event,
            provider=SumUpCheckout.identifier,
        )
    except (OrderPayment.DoesNotExist, ValueError):
        logger.info("Ignoring SumUp webhook for unknown payment %s", payment)
        return HttpResponse(status=204)

    stored_checkout_id = (payment_obj.info_data or {}).get("checkout_id")
    if stored_checkout_id != checkout_id:
        logger.info(
            "Ignoring SumUp webhook with mismatched checkout ID on payment %s",
            payment_obj.full_id,
        )
        return HttpResponse(status=204)

    try:
        sync_payment(payment_obj)
    except SumUpError as exc:
        logger.warning("Webhook sync failed for %s: %s", payment_obj.full_id, exc)
        return HttpResponse(status=503)

    return HttpResponse(status=204)


class ControlSyncView(EventPermissionRequiredMixin, View):
    permission = "event.orders:write"

    def post(self, request: HttpRequest, organizer: str, event: str, payment: str) -> HttpResponse:
        try:
            payment_obj = OrderPayment.objects.select_related("order").get(
                pk=int(payment),
                order__event=request.event,
                provider=SumUpCheckout.identifier,
            )
        except (OrderPayment.DoesNotExist, ValueError) as exc:
            raise Http404("Payment not found.") from exc

        provider = payment_obj.payment_provider
        sandbox = payment_obj.order.testmode
        _api_key, merchant_code = provider.get_credentials(sandbox=sandbox)

        try:
            with provider.get_client(sandbox=sandbox) as client:
                sync_payment(payment_obj, client=client)
                ext_refund = None
                if merchant_code and (payment_obj.info_data or {}).get("transaction_id"):
                    for transit_refund in payment_obj.refunds.filter(
                        state=OrderRefund.REFUND_STATE_TRANSIT
                    ):
                        reconcile_transit_refund(transit_refund, client, merchant_code)
                    ext_refund = sync_external_refunds(payment_obj, client, merchant_code)
        except (SumUpError, PaymentException) as exc:
            msg = exc.message if isinstance(exc, SumUpError) else str(exc)
            messages.error(
                request,
                _("Could not synchronize with SumUp: %(msg)s") % {"msg": msg},
            )
        else:
            if ext_refund is not None:
                messages.success(
                    request,
                    _("Synchronized with SumUp and recorded an external refund of %(amount)s.")
                    % {"amount": ext_refund.amount},
                )
            else:
                messages.success(request, _("Payment status synchronized with SumUp."))

        return redirect(
            reverse(
                "control:event.order",
                kwargs={
                    "organizer": request.organizer.slug,
                    "event": request.event.slug,
                    "code": payment_obj.order.code,
                },
            )
        )
