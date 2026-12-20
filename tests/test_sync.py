from __future__ import annotations

import json
from decimal import Decimal

import pytest
import responses
from django_scopes import scope
from pretix.base.models import Order, OrderPayment, OrderRefund

from pretix_sumup_checkout.client import BASE_URL, SumUpClient
from pretix_sumup_checkout.sync import (
    Action,
    decide,
    reconcile_transit_refund,
    sum_sumup_refunds,
    sync_external_refunds,
    sync_payment,
)

ALL_PAYMENT_STATES = [
    OrderPayment.PAYMENT_STATE_CREATED,
    OrderPayment.PAYMENT_STATE_PENDING,
    OrderPayment.PAYMENT_STATE_CONFIRMED,
    OrderPayment.PAYMENT_STATE_FAILED,
    OrderPayment.PAYMENT_STATE_CANCELED,
    OrderPayment.PAYMENT_STATE_REFUNDED,
]


class TestDecideMatrix:
    @pytest.mark.parametrize(
        ("checkout_status", "payment_state", "amount_matches", "expected"),
        [
            # PAID + matching amount
            ("PAID", OrderPayment.PAYMENT_STATE_CREATED, True, Action.CONFIRM),
            ("PAID", OrderPayment.PAYMENT_STATE_PENDING, True, Action.CONFIRM),
            ("PAID", OrderPayment.PAYMENT_STATE_FAILED, True, Action.CONFIRM),
            ("PAID", OrderPayment.PAYMENT_STATE_CANCELED, True, Action.CONFIRM),
            ("PAID", OrderPayment.PAYMENT_STATE_CONFIRMED, True, Action.NOOP),
            ("PAID", OrderPayment.PAYMENT_STATE_REFUNDED, True, Action.NOOP),
            # PAID + mismatching amount
            ("PAID", OrderPayment.PAYMENT_STATE_CREATED, False, Action.FLAG_MISMATCH),
            ("PAID", OrderPayment.PAYMENT_STATE_PENDING, False, Action.FLAG_MISMATCH),
            ("PAID", OrderPayment.PAYMENT_STATE_FAILED, False, Action.FLAG_MISMATCH),
            ("PAID", OrderPayment.PAYMENT_STATE_CANCELED, False, Action.FLAG_MISMATCH),
            ("PAID", OrderPayment.PAYMENT_STATE_CONFIRMED, False, Action.NOOP),
            ("PAID", OrderPayment.PAYMENT_STATE_REFUNDED, False, Action.NOOP),
            # PENDING
            ("PENDING", OrderPayment.PAYMENT_STATE_CREATED, True, Action.MARK_PENDING),
            ("PENDING", OrderPayment.PAYMENT_STATE_PENDING, True, Action.NOOP),
            ("PENDING", OrderPayment.PAYMENT_STATE_CONFIRMED, True, Action.NOOP),
            ("PENDING", OrderPayment.PAYMENT_STATE_FAILED, True, Action.NOOP),
            ("PENDING", OrderPayment.PAYMENT_STATE_CANCELED, True, Action.NOOP),
            ("PENDING", OrderPayment.PAYMENT_STATE_REFUNDED, True, Action.NOOP),
            # FAILED
            ("FAILED", OrderPayment.PAYMENT_STATE_CREATED, True, Action.FAIL),
            ("FAILED", OrderPayment.PAYMENT_STATE_PENDING, True, Action.FAIL),
            ("FAILED", OrderPayment.PAYMENT_STATE_CONFIRMED, True, Action.NOOP),
            ("FAILED", OrderPayment.PAYMENT_STATE_FAILED, True, Action.NOOP),
            ("FAILED", OrderPayment.PAYMENT_STATE_CANCELED, True, Action.NOOP),
            ("FAILED", OrderPayment.PAYMENT_STATE_REFUNDED, True, Action.NOOP),
            # EXPIRED
            ("EXPIRED", OrderPayment.PAYMENT_STATE_CREATED, True, Action.FAIL_SILENT),
            ("EXPIRED", OrderPayment.PAYMENT_STATE_PENDING, True, Action.FAIL_SILENT),
            ("EXPIRED", OrderPayment.PAYMENT_STATE_CONFIRMED, True, Action.NOOP),
            ("EXPIRED", OrderPayment.PAYMENT_STATE_FAILED, True, Action.NOOP),
            ("EXPIRED", OrderPayment.PAYMENT_STATE_CANCELED, True, Action.NOOP),
            ("EXPIRED", OrderPayment.PAYMENT_STATE_REFUNDED, True, Action.NOOP),
            # Unknown
            ("CHARGEBACK", OrderPayment.PAYMENT_STATE_PENDING, True, Action.UNKNOWN),
            (None, OrderPayment.PAYMENT_STATE_PENDING, True, Action.UNKNOWN),
        ],
    )
    def test_exhaustive_decide(self, checkout_status, payment_state, amount_matches, expected):
        assert decide(checkout_status, payment_state, amount_matches) == expected


class TestSyncPayment:
    @responses.activate
    def test_confirm_paid_checkout(self, env, make_order_and_payment, load_fixture_text):
        organizer, _, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "23b2bca5-c5c4-480a-807f-ed6b0b3bc36f"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/23b2bca5-c5c4-480a-807f-ed6b0b3bc36f",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )
        client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)

        with scope(organizer=organizer):
            action = sync_payment(payment, client=client)
            order.refresh_from_db()
            assert action == Action.CONFIRM
            assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
            assert order.status == Order.STATUS_PAID
            assert payment.info_data["transaction_id"] == "acf9caea-64b7-4f60-9eb7-811025fb752e"
            assert payment.info_data["transaction_code"] == "TAAA7746TYK"
            assert payment.info_data["payment_type"] == "ECOM"
            assert "last_sync" in payment.info_data

    @responses.activate
    def test_amount_mismatch_flags_without_confirming(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, _, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("25.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "23b2bca5-c5c4-480a-807f-ed6b0b3bc36f"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/23b2bca5-c5c4-480a-807f-ed6b0b3bc36f",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )
        client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)

        with scope(organizer=organizer):
            action = sync_payment(payment, client=client)
            order.refresh_from_db()
            assert action == Action.FLAG_MISMATCH
            assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
            assert order.status == Order.STATUS_PENDING
            assert (
                order.all_logentries()
                .filter(action_type="pretix_sumup_checkout.amount_mismatch")
                .count()
                == 1
            )
            # Re-syncing must not spam duplicate audit log entries.
            assert sync_payment(payment, client=client) == Action.FLAG_MISMATCH
            assert (
                order.all_logentries()
                .filter(action_type="pretix_sumup_checkout.amount_mismatch")
                .count()
                == 1
            )

    @responses.activate
    def test_failed_checkout_fails_payment(self, env, make_order_and_payment, load_fixture_text):
        organizer, _, _, _ = env
        _, payment = make_order_and_payment(
            amount=Decimal("11.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-declined"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-declined",
            body=load_fixture_text("checkout_declined_11"),
            status=200,
            content_type="application/json",
        )
        client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)

        with scope(organizer=organizer):
            action = sync_payment(payment, client=client)
            assert action == Action.FAIL
            assert payment.state == OrderPayment.PAYMENT_STATE_FAILED

    @responses.activate
    def test_expired_checkout_fails_silently(
        self, env, make_order_and_payment, load_fixture_text, mailoutbox
    ):
        organizer, _, _, _ = env
        _, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-expired"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-expired",
            body=load_fixture_text("checkout_deleted"),
            status=200,
            content_type="application/json",
        )
        client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)

        with scope(organizer=organizer):
            action = sync_payment(payment, client=client)
            assert action == Action.FAIL_SILENT
            assert payment.state == OrderPayment.PAYMENT_STATE_FAILED
            assert len(mailoutbox) == 0

    @responses.activate
    def test_sold_out_quota_exceeded_does_not_raise(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, _, _, quota = env
        quota.size = 0
        quota.save()

        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            order_status=Order.STATUS_EXPIRED,
            info={"checkout_id": "chk-quota"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-quota",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )
        client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)

        with scope(organizer=organizer):
            action = sync_payment(payment, client=client)
            order.refresh_from_db()
            assert action == Action.CONFIRM
            assert order.status == Order.STATUS_EXPIRED
            assert (
                order.all_logentries()
                .filter(action_type="pretix.event.order.quotaexceeded")
                .exists()
            )


class TestRefundHelpers:
    def test_sum_sumup_refunds_filters_payout_and_failed(self, load_fixture):
        paid = load_fixture("transaction_paid")
        assert sum_sumup_refunds(paid) == (Decimal("0.00"), False)

        partial = load_fixture("transaction_partial_refund")
        assert sum_sumup_refunds(partial) == (Decimal("4.0"), False)

        full = load_fixture("transaction_full_refund")
        assert sum_sumup_refunds(full) == (Decimal("10.0"), False)

        synthetic = {
            "transaction_events": [
                {"event_type": "PAYOUT", "status": "PENDING", "amount": Decimal("9.75")},
                {"event_type": "REFUND", "status": "FAILED", "amount": Decimal("5.00")},
                {"event_type": "REFUND", "status": "PENDING", "amount": Decimal("2.00")},
                {"event_type": "REFUND", "status": "SUCCESSFUL", "amount": Decimal("3.00")},
            ]
        }
        assert sum_sumup_refunds(synthetic) == (Decimal("3.00"), True)

    @responses.activate
    def test_reconcile_transit_refund_marks_done_when_settled(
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
            client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)
            result = reconcile_transit_refund(refund, client, "M_SANDBOX_01")
            assert result == "done"
            assert refund.state == OrderRefund.REFUND_STATE_DONE

    @responses.activate
    def test_reconcile_transit_refund_marks_failed_when_not_applied(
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
                body=load_fixture_text("transaction_paid"),
                status=200,
                content_type="application/json",
            )
            client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)
            result = reconcile_transit_refund(refund, client, "M_SANDBOX_01")
            assert result == "failed"
            assert refund.state == OrderRefund.REFUND_STATE_FAILED

    @responses.activate
    def test_sync_external_refunds_is_idempotent(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, _, _, _ = env
        _, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={"transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e"},
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_partial_refund"),
            status=200,
            content_type="application/json",
        )
        client = SumUpClient("sup_sk_sandbox_test", retry_backoff=0)

        with scope(organizer=organizer):
            first = sync_external_refunds(payment, client, "M_SANDBOX_01")
            assert first is not None
            assert first.amount == Decimal("4.00")

            second = sync_external_refunds(payment, client, "M_SANDBOX_01")
            assert second is None
