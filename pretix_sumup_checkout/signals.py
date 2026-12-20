"""Signal receivers: provider registration, periodic sync, and log entry display."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.dispatch import receiver
from django.utils.dateparse import parse_datetime
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from django_scopes import scope, scopes_disabled
from pretix.base.models import OrderPayment, OrderRefund
from pretix.base.signals import logentry_display, periodic_task, register_payment_providers

from .provider import SumUpCheckout
from .sync import reconcile_transit_refund, sync_payment

logger = logging.getLogger(__name__)

PAYMENT_POLL_WINDOW = timedelta(hours=24)
MIN_RESYNC_INTERVAL = timedelta(minutes=2)
REFUND_RECOVERY_WINDOW = timedelta(days=7)


@receiver(register_payment_providers, dispatch_uid="sumup_checkout_register_provider")
def register_payment_provider(sender, **kwargs):
    return SumUpCheckout


@receiver(periodic_task, dispatch_uid="sumup_checkout_periodic_sync")
def periodic_sync(sender, **kwargs):
    cutoff_payment = now() - PAYMENT_POLL_WINDOW
    cutoff_recent = now() - MIN_RESYNC_INTERVAL
    cutoff_refund = now() - REFUND_RECOVERY_WINDOW

    with scopes_disabled():
        open_payments = list(
            OrderPayment.objects.select_related("order", "order__event", "order__event__organizer")
            .filter(
                provider=SumUpCheckout.identifier,
                state__in=(
                    OrderPayment.PAYMENT_STATE_CREATED,
                    OrderPayment.PAYMENT_STATE_PENDING,
                ),
                created__gte=cutoff_payment,
            )
            .order_by("created")
        )
        transit_refunds = list(
            OrderRefund.objects.select_related(
                "order", "order__event", "order__event__organizer", "payment"
            )
            .filter(
                provider=SumUpCheckout.identifier,
                state=OrderRefund.REFUND_STATE_TRANSIT,
                created__gte=cutoff_refund,
            )
            .order_by("created")
        )

    for payment in open_payments:
        last_sync_raw = (payment.info_data or {}).get("last_sync")
        if last_sync_raw:
            last_sync = parse_datetime(last_sync_raw)
            if last_sync is not None and last_sync > cutoff_recent:
                continue
        with scope(organizer=payment.order.event.organizer):
            try:
                with payment.payment_provider.get_client(sandbox=payment.order.testmode) as client:
                    sync_payment(payment, client=client)
            except Exception as exc:
                logger.warning(
                    "Periodic SumUp sync failed for payment %s: %s", payment.full_id, exc
                )

    for refund in transit_refunds:
        with scope(organizer=refund.order.event.organizer):
            try:
                provider = refund.payment_provider
                sandbox = refund.order.testmode
                _api_key, merchant_code = provider.get_credentials(sandbox=sandbox)
                if not merchant_code:
                    continue
                with provider.get_client(sandbox=sandbox) as client:
                    reconcile_transit_refund(refund, client, merchant_code)
            except Exception as exc:
                logger.warning(
                    "Periodic SumUp refund recovery failed for refund %s: %s",
                    refund.full_id,
                    exc,
                )


@receiver(logentry_display, dispatch_uid="sumup_checkout_logentry_display")
def pretixcontrol_logentry_display(sender, logentry, **kwargs):
    if logentry.action_type == "pretix_sumup_checkout.amount_mismatch":
        return _(
            "SumUp reported a paid checkout whose amount or currency did not match the order. "
            "Payment was not confirmed automatically."
        )
    if logentry.action_type == "pretix_sumup_checkout.checkout_error":
        return _("SumUp checkout creation failed.")
    if logentry.action_type == "pretix_sumup_checkout.refund_transit":
        return _(
            "SumUp refund returned an ambiguous response and was left in transit for automatic "
            "reconciliation."
        )
    return None
