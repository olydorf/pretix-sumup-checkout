from __future__ import annotations

import json
import re
from datetime import timedelta
from decimal import Decimal

import pytest
import responses
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scope
from pretix.base.models import Order, OrderPayment, Team, User
from pretix.multidomain.urlreverse import eventreverse

from pretix_sumup_checkout.client import BASE_URL
from pretix_sumup_checkout.provider import SECRET_TAG


class TestPayView:
    def test_pay_view_renders_widget_with_strict_nonce_csp(
        self, client, env, make_order_and_payment
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={
                "checkout_id": "chk-123",
                "hosted_checkout_url": "https://checkout.sumup.com/pay/c-chk-123",
                "valid_until": (now() + timedelta(minutes=20)).isoformat(),
            },
        )
        with scope(organizer=organizer):
            secret = order.tagged_secret(SECRET_TAG)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:pay",
                kwargs={"order": order.code, "payment": payment.pk, "hash": secret},
            )

        resp = client.get(url)
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert 'id="sumup-config"' in body
        assert "chk-123" in body
        assert "X-Frame-Options" not in resp.headers

        csp = resp.headers.get("Content-Security-Policy", "")
        assert "https://*.sumup.com" in csp
        script_src = next(
            (part.strip() for part in csp.split(";") if part.strip().startswith("script-src ")),
            "",
        )
        match = re.search(r"'nonce-([^']+)'", script_src)
        assert match is not None
        assert match.group(1) in body
        assert "'unsafe-inline'" not in script_src

    @pytest.mark.parametrize(
        ("selected", "expect_gpay"),
        [
            (None, True),
            ([], True),
            (["card", "apple_pay"], False),
            (["card", "google_pay"], True),
        ],
        ids=["unset", "empty", "without-google-pay", "with-google-pay"],
    )
    def test_pay_view_limits_payment_methods(
        self, client, env, make_order_and_payment, selected, expect_gpay
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={
                "checkout_id": "chk-123",
                "valid_until": (now() + timedelta(minutes=20)).isoformat(),
            },
        )
        with scope(organizer=organizer):
            event.settings.set("payment_sumup_checkout_google_pay_merchant_id", "BCR2DN4T12345678")
            if selected is not None:
                event.settings.set("payment_sumup_checkout_payment_methods", selected)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:pay",
                kwargs={
                    "order": order.code,
                    "payment": payment.pk,
                    "hash": order.tagged_secret(SECRET_TAG),
                },
            )

        resp = client.get(url)
        assert resp.status_code == 200
        match = re.search(
            r'<script id="sumup-config" type="application/json">(.*?)</script>',
            resp.content.decode("utf-8"),
        )
        assert match is not None
        config = json.loads(match.group(1))
        assert config.get("paymentMethods") == (selected or None)
        assert ("googlePay" in config) is expect_gpay
        csp = resp.headers.get("Content-Security-Policy", "")
        assert ("https://pay.google.com" in csp) is expect_gpay

    @pytest.mark.parametrize(
        ("setting", "expected"),
        [(None, []), ("example.org\nwww.example.org", ["example.org", "www.example.org"])],
    )
    def test_pay_view_passes_apple_pay_domains(
        self, client, env, make_order_and_payment, setting, expected
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={
                "checkout_id": "chk-123",
                "valid_until": (now() + timedelta(minutes=20)).isoformat(),
            },
        )
        with scope(organizer=organizer):
            if setting is not None:
                event.settings.set("payment_sumup_checkout_apple_pay_domains", setting)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:pay",
                kwargs={
                    "order": order.code,
                    "payment": payment.pk,
                    "hash": order.tagged_secret(SECRET_TAG),
                },
            )

        match = re.search(
            r'<script id="sumup-config" type="application/json">(.*?)</script>',
            client.get(url).content.decode("utf-8"),
        )
        assert match is not None
        assert json.loads(match.group(1))["applePayDomains"] == expected

    def test_pay_view_google_pay_adds_csp_directives(self, client, env, make_order_and_payment):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={
                "checkout_id": "chk-gpay",
                "valid_until": (now() + timedelta(minutes=20)).isoformat(),
            },
        )
        with scope(organizer=organizer):
            event.settings.set("payment_sumup_checkout_google_pay_merchant_id", "BCR2DN4T12345678")
            secret = order.tagged_secret(SECRET_TAG)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:pay",
                kwargs={"order": order.code, "payment": payment.pk, "hash": secret},
            )

        resp = client.get(url)
        assert resp.status_code == 200
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "https://pay.google.com" in csp
        assert "BCR2DN4T12345678" in resp.content.decode("utf-8")

    def test_pay_view_rejects_bad_hmac(self, client, env, make_order_and_payment):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(info={"checkout_id": "chk-123"})
        with scope(organizer=organizer):
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:pay",
                kwargs={"order": order.code, "payment": payment.pk, "hash": "invalidhash123"},
            )
        assert client.get(url).status_code == 404

    @responses.activate
    def test_pay_view_expired_checkout_shows_expired_notice(
        self, client, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={
                "checkout_id": "chk-old",
                "valid_until": (now() - timedelta(minutes=5)).isoformat(),
            },
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-old",
            body=load_fixture_text("checkout_created_pending"),
            status=200,
            content_type="application/json",
        )
        with scope(organizer=organizer):
            secret = order.tagged_secret(SECRET_TAG)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:pay",
                kwargs={"order": order.code, "payment": payment.pk, "hash": secret},
            )
        resp = client.get(url)
        assert resp.status_code == 200
        assert 'id="sumup-config"' not in resp.content.decode("utf-8")


class TestReturnViewAndWebhook:
    @responses.activate
    def test_return_view_confirms_and_redirects_paid(
        self, client, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-paid"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-paid",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )
        with scope(organizer=organizer):
            secret = order.tagged_secret(SECRET_TAG)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:return",
                kwargs={"order": order.code, "payment": payment.pk, "hash": secret},
            )
        resp = client.get(url)
        assert resp.status_code == 302
        assert resp["Location"].endswith("?paid=yes")

    @responses.activate
    def test_return_view_outage_redirects_without_paid_flag(
        self, client, env, make_order_and_payment
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-down"},
        )
        responses.get(f"{BASE_URL}/v0.1/checkouts/chk-down", status=503, body="Down")
        responses.get(f"{BASE_URL}/v0.1/checkouts/chk-down", status=503, body="Down")
        with scope(organizer=organizer):
            secret = order.tagged_secret(SECRET_TAG)
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:return",
                kwargs={"order": order.code, "payment": payment.pk, "hash": secret},
            )
        resp = client.get(url)
        assert resp.status_code == 302
        assert not resp["Location"].endswith("?paid=yes")

    @responses.activate
    def test_webhook_blocks_forged_checkout_id_before_api_call(
        self, client, env, make_order_and_payment
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(info={"checkout_id": "real-checkout-id"})
        with scope(organizer=organizer):
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:webhook",
                kwargs={"payment": payment.pk},
            )
        resp = client.post(
            url,
            data=json.dumps({"event_type": "CHECKOUT_STATUS_CHANGED", "id": "forged-id"}),
            content_type="application/json",
        )
        assert resp.status_code == 204
        assert len(responses.calls) == 0

    @responses.activate
    def test_webhook_returns_503_on_sumup_outage(self, client, env, make_order_and_payment):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(info={"checkout_id": "chk-outage"})
        responses.get(f"{BASE_URL}/v0.1/checkouts/chk-outage", status=503, body="Down")
        responses.get(f"{BASE_URL}/v0.1/checkouts/chk-outage", status=503, body="Down")
        with scope(organizer=organizer):
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:webhook",
                kwargs={"payment": payment.pk},
            )
        resp = client.post(
            url,
            data=json.dumps({"event_type": "CHECKOUT_STATUS_CHANGED", "id": "chk-outage"}),
            content_type="application/json",
        )
        assert resp.status_code == 503

    def test_webhook_ignores_unknown_event_and_rejects_bad_json(
        self, client, env, make_order_and_payment
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(info={"checkout_id": "chk-1"})
        with scope(organizer=organizer):
            url = eventreverse(
                event,
                "plugins:pretix_sumup_checkout:webhook",
                kwargs={"payment": payment.pk},
            )
        assert client.post(url, data="not-json", content_type="application/json").status_code == 400
        resp = client.post(
            url,
            data=json.dumps({"event_type": "SOME_FUTURE_EVENT", "id": "chk-1"}),
            content_type="application/json",
        )
        assert resp.status_code == 204


class TestControlSyncView:
    @responses.activate
    def test_control_sync_creates_external_refund_for_authorized_organizer(
        self, client, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={
                "checkout_id": "23b2bca5-c5c4-480a-807f-ed6b0b3bc36f",
                "transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e",
            },
        )
        user = User.objects.create_user("admin@example.com", "secretpass")
        team = Team.objects.create(
            organizer=organizer,
            name="Admins",
            all_events=True,
            all_event_permissions=True,
        )
        team.members.add(user)

        url = reverse(
            "plugins:pretix_sumup_checkout:control_sync",
            kwargs={"organizer": organizer.slug, "event": event.slug, "payment": payment.pk},
        )

        # Unauthenticated request is redirected to login
        assert client.post(url).status_code == 302

        # Authenticated outsider gets 404; team member without event.orders:write gets 403
        unprivileged = User.objects.create_user("viewer@example.com", "secretpass")
        client.force_login(unprivileged)
        assert client.post(url).status_code == 404

        readonly_team = Team.objects.create(
            organizer=organizer,
            name="Viewers",
            all_events=True,
            all_event_permissions=False,
        )
        readonly_team.members.add(unprivileged)
        assert client.post(url).status_code == 403

        client.force_login(user)
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/23b2bca5-c5c4-480a-807f-ed6b0b3bc36f",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_partial_refund"),
            status=200,
            content_type="application/json",
        )
        resp = client.post(url)
        assert resp.status_code == 302
        with scope(organizer=organizer):
            assert order.refunds.filter(amount=Decimal("4.00")).exists()
