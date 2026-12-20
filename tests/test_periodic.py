from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import responses
from django.utils.timezone import now
from django_scopes import scope
from pretix.base.models import Order, OrderPayment, OrderRefund

from pretix_sumup_checkout.client import BASE_URL
from pretix_sumup_checkout.signals import periodic_sync


class TestPeriodicSync:
    @responses.activate
    def test_periodic_sync_polls_open_payments_and_respects_windows(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, _, _, _ = env
        _, eligible = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-eligible"},
        )
        _, recently_synced = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={
                "checkout_id": "chk-recent",
                "last_sync": (now() - timedelta(seconds=30)).isoformat(),
            },
        )
        _, too_old = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-old"},
        )
        with scope(organizer=organizer):
            OrderPayment.objects.filter(pk=too_old.pk).update(created=now() - timedelta(hours=30))

        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-eligible",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )

        # Runs outside any active django_scopes context, matching pretix cron.
        periodic_sync(sender=None)

        assert len(responses.calls) == 1
        with scope(organizer=organizer):
            eligible.refresh_from_db()
            recently_synced.refresh_from_db()
            too_old.refresh_from_db()
            assert eligible.state == OrderPayment.PAYMENT_STATE_CONFIRMED
            assert recently_synced.state == OrderPayment.PAYMENT_STATE_PENDING
            assert too_old.state == OrderPayment.PAYMENT_STATE_PENDING

    @responses.activate
    def test_periodic_sync_recovers_transit_refunds(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, _, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={"transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e"},
        )
        with scope(organizer=organizer):
            refund = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_TRANSIT,
                amount=Decimal("4.00"),
                provider="sumup_checkout",
                info=json.dumps(
                    {
                        "transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e",
                        "refunded_before": "0.00",
                    }
                ),
            )

        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_partial_refund"),
            status=200,
            content_type="application/json",
        )

        periodic_sync(sender=None)

        with scope(organizer=organizer):
            refund.refresh_from_db()
            assert refund.state == OrderRefund.REFUND_STATE_DONE
