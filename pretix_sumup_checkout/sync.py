"""Payment and refund synchronization against SumUp's API."""

from __future__ import annotations

import json
import logging
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from django.db import transaction
from django.db.models import Sum
from django.utils.timezone import now
from pretix.base.models import OrderPayment, OrderRefund, Quota
from pretix.helpers.database import OF_SELF

from .client import SumUpClient

logger = logging.getLogger(__name__)

SETTLED_REFUND_STATUSES = frozenset({"REFUNDED", "SUCCESSFUL"})
OPEN_PAYMENT_STATES = frozenset(
    {
        OrderPayment.PAYMENT_STATE_CREATED,
        OrderPayment.PAYMENT_STATE_PENDING,
    }
)
RECOVERABLE_PAYMENT_STATES = frozenset(
    {
        OrderPayment.PAYMENT_STATE_CREATED,
        OrderPayment.PAYMENT_STATE_PENDING,
        OrderPayment.PAYMENT_STATE_FAILED,
        OrderPayment.PAYMENT_STATE_CANCELED,
    }
)
TERMINAL_PAID_STATES = frozenset(
    {
        OrderPayment.PAYMENT_STATE_CONFIRMED,
        OrderPayment.PAYMENT_STATE_REFUNDED,
    }
)


class Action(StrEnum):
    CONFIRM = "confirm"
    FLAG_MISMATCH = "flag_mismatch"
    MARK_PENDING = "mark_pending"
    FAIL = "fail"
    FAIL_SILENT = "fail_silent"
    NOOP = "noop"
    UNKNOWN = "unknown"


def decide(checkout_status: str | None, payment_state: str, amount_matches: bool) -> Action:
    """Pure state-transition decision table mapping SumUp checkout + pretix state to an action."""
    if checkout_status == "PAID":
        if payment_state in TERMINAL_PAID_STATES:
            return Action.NOOP
        if payment_state in RECOVERABLE_PAYMENT_STATES:
            return Action.CONFIRM if amount_matches else Action.FLAG_MISMATCH
        return Action.NOOP

    if checkout_status == "PENDING":
        if payment_state == OrderPayment.PAYMENT_STATE_CREATED:
            return Action.MARK_PENDING
        return Action.NOOP

    if checkout_status == "FAILED":
        if payment_state in OPEN_PAYMENT_STATES:
            return Action.FAIL
        return Action.NOOP

    if checkout_status == "EXPIRED":
        if payment_state in OPEN_PAYMENT_STATES:
            return Action.FAIL_SILENT
        return Action.NOOP

    return Action.UNKNOWN


def to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def extract_successful_transaction(checkout: dict[str, Any]) -> dict[str, Any] | None:
    """Return the first SUCCESSFUL transaction embedded in a SumUp checkout payload."""
    for txn in checkout.get("transactions") or ():
        if isinstance(txn, dict) and txn.get("status") == "SUCCESSFUL":
            return txn
    if checkout.get("transaction_id"):
        return {
            "id": checkout["transaction_id"],
            "transaction_code": checkout.get("transaction_code"),
        }
    return None


def _checkout_amount_matches(checkout: dict[str, Any], payment: OrderPayment) -> bool:
    received_amount = to_decimal(checkout.get("amount"))
    received_currency = str(checkout.get("currency") or "").upper()
    expected_currency = payment.order.event.currency.upper()
    return received_amount == payment.amount and received_currency == expected_currency


def sync_payment(payment: OrderPayment, client: SumUpClient | None = None) -> Action:
    """Fetch checkout state from SumUp and apply the resulting transition to pretix."""
    info = payment.info_data or {}
    checkout_id = info.get("checkout_id")
    if not checkout_id:
        return Action.NOOP

    # HTTP call must run outside any database transaction.
    if client is None:
        with payment.payment_provider.get_client(sandbox=payment.order.testmode) as owned_client:
            checkout = owned_client.get_checkout(checkout_id)
    else:
        checkout = client.get_checkout(checkout_id)
    checkout_status = checkout.get("status")
    txn = extract_successful_transaction(checkout)

    with transaction.atomic():
        locked = OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
        updated_info = dict(locked.info_data or {})
        updated_info["status"] = checkout_status
        if checkout.get("valid_until"):
            updated_info["valid_until"] = checkout["valid_until"]
        updated_info["last_sync"] = now().isoformat()

        if txn:
            if txn.get("id"):
                updated_info["transaction_id"] = txn["id"]
            if txn.get("transaction_code"):
                updated_info["transaction_code"] = txn["transaction_code"]
            if txn.get("payment_type"):
                updated_info["payment_type"] = txn["payment_type"]
            if txn.get("auth_code"):
                updated_info["auth_code"] = txn["auth_code"]

        amount_matches = _checkout_amount_matches(checkout, locked)
        action = decide(checkout_status, locked.state, amount_matches)
        should_log_mismatch = action == Action.FLAG_MISMATCH and not updated_info.get(
            "mismatch_logged"
        )
        if should_log_mismatch:
            updated_info["mismatch_logged"] = True

        locked.info_data = updated_info
        if action == Action.MARK_PENDING:
            locked.state = OrderPayment.PAYMENT_STATE_PENDING
            locked.save(update_fields=["state", "info"])
        else:
            locked.save(update_fields=["info"])

    # Apply terminal state transitions outside the metadata lock.
    if action == Action.CONFIRM:
        try:
            locked.confirm()
        except Quota.QuotaExceededException as exc:
            logger.warning(
                "Quota exceeded confirming SumUp payment %s for order %s",
                locked.full_id,
                locked.order.code,
            )
            locked.order.log_action(
                "pretix.event.order.quotaexceeded",
                data={"message": str(exc)},
            )
    elif action == Action.FAIL:
        locked.fail(send_mail=True)
    elif action == Action.FAIL_SILENT:
        locked.fail(send_mail=False)
    elif action == Action.FLAG_MISMATCH and should_log_mismatch:
        logger.error(
            "SumUp amount/currency mismatch on payment %s: expected %s %s, got %s %s",
            locked.full_id,
            locked.amount,
            locked.order.event.currency,
            checkout.get("amount"),
            checkout.get("currency"),
        )
        locked.order.log_action(
            "pretix_sumup_checkout.amount_mismatch",
            data={
                "payment": locked.full_id,
                "checkout_id": checkout_id,
                "expected_amount": str(locked.amount),
                "expected_currency": locked.order.event.currency,
                "received_amount": str(checkout.get("amount")),
                "received_currency": str(checkout.get("currency")),
            },
        )
    elif action == Action.UNKNOWN:
        logger.warning(
            "Unknown SumUp checkout status %r for payment %s (checkout %s)",
            checkout_status,
            locked.full_id,
            checkout_id,
        )

    payment.refresh_from_db()
    return action


def sum_sumup_refunds(txn: dict[str, Any]) -> tuple[Decimal, bool]:
    """Return (settled_refund_total, has_pending_refund) from transaction_events."""
    total = Decimal("0.00")
    has_pending = False
    for event in txn.get("transaction_events") or ():
        if not isinstance(event, dict) or event.get("event_type") != "REFUND":
            continue
        status = event.get("status")
        if status in SETTLED_REFUND_STATUSES:
            amount = to_decimal(event.get("amount"))
            if amount is not None:
                total += amount
        elif status == "PENDING":
            has_pending = True
    return total, has_pending


def reconcile_transit_refund(
    refund: OrderRefund,
    client: SumUpClient,
    merchant_code: str,
) -> str:
    """Resolve an in-transit refund by comparing SumUp's settled refund total to baseline."""
    info = refund.info_data or {}
    payment_info = (refund.payment.info_data or {}) if refund.payment else {}
    transaction_id = info.get("transaction_id") or payment_info.get("transaction_id")
    before = to_decimal(info.get("refunded_before"))
    if not transaction_id or before is None:
        return "transit"

    # HTTP call must run outside any database transaction.
    txn = client.get_transaction(merchant_code, transaction_id)
    after, has_pending = sum_sumup_refunds(txn)

    if after - before >= refund.amount:
        with transaction.atomic():
            locked = OrderRefund.objects.select_for_update(of=OF_SELF).get(pk=refund.pk)
            if locked.state == OrderRefund.REFUND_STATE_TRANSIT:
                updated = dict(locked.info_data or {})
                updated["reconciled_at"] = now().isoformat()
                locked.info_data = updated
                locked.save(update_fields=["info"])
                locked.done()
        refund.refresh_from_db()
        return "done"

    if not has_pending and after == before:
        with transaction.atomic():
            locked = OrderRefund.objects.select_for_update(of=OF_SELF).get(pk=refund.pk)
            if locked.state == OrderRefund.REFUND_STATE_TRANSIT:
                updated = dict(locked.info_data or {})
                updated["error"] = "Refund was not recorded by SumUp after ambiguous response."
                locked.info_data = updated
                locked.state = OrderRefund.REFUND_STATE_FAILED
                locked.execution_date = now()
                locked.save(update_fields=["state", "execution_date", "info"])
                locked.order.log_action(
                    "pretix.event.order.refund.failed",
                    data={"local_id": locked.local_id, "provider": locked.provider},
                )
        refund.refresh_from_db()
        return "failed"

    if not has_pending and after > before:
        logger.warning(
            "Partial SumUp refund discrepancy on refund %s: expected %s, observed delta %s",
            refund.full_id,
            refund.amount,
            after - before,
        )

    return "transit"


def sync_external_refunds(
    payment: OrderPayment,
    client: SumUpClient,
    merchant_code: str,
) -> OrderRefund | None:
    """Create a pretix external refund for any refund amount recorded directly in SumUp."""
    transaction_id = (payment.info_data or {}).get("transaction_id")
    if not transaction_id:
        return None

    # HTTP call must run outside any database transaction.
    txn = client.get_transaction(merchant_code, transaction_id)
    sumup_refunded, _ = sum_sumup_refunds(txn)

    with transaction.atomic():
        locked = OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
        pretix_refunded = locked.refunds.filter(
            state__in=(
                OrderRefund.REFUND_STATE_DONE,
                OrderRefund.REFUND_STATE_TRANSIT,
                OrderRefund.REFUND_STATE_EXTERNAL,
            )
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

        delta = sumup_refunded - pretix_refunded
        if delta <= Decimal("0.00"):
            return None

        return locked.create_external_refund(
            amount=delta,
            info=json.dumps(
                {
                    "transaction_id": transaction_id,
                    "source": "sumup_dashboard_sync",
                }
            ),
        )
