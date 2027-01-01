from __future__ import annotations

import configparser
import json
from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import requests
import responses
from django.contrib.sessions.backends.db import SessionStore
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import QueryDict
from django.test import RequestFactory
from django.utils.timezone import now
from django.utils.translation import override
from django_scopes import scope
from i18nfield.strings import LazyI18nString
from pretix.base.forms import SECRET_REDACTED
from pretix.base.models import Order, OrderPayment, OrderRefund
from pretix.base.payment import PaymentException
from pretix.control.forms.event import ProviderForm

from pretix_sumup_checkout.client import BASE_URL
from pretix_sumup_checkout.provider import SumUpCheckout


def _make_request(event, iframe_session: bool = False):
    req = RequestFactory().get("/")
    req.event = event
    session = SessionStore()
    session.create()
    session["iframe_session"] = iframe_session
    req.session = session
    return req


class TestProviderSettings:
    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            ({"en": "", "de": ""}, "Card payment with SumUp"),
            ({"en": "Pay online", "de": "Online zahlen"}, "Pay online"),
        ],
    )
    def test_public_name_is_resolved(self, env, stored, expected):
        organizer, event, _, _ = env
        with scope(organizer=organizer), override("en"):
            event.settings.set("payment_sumup_checkout_public_name", LazyI18nString(stored))
            assert SumUpCheckout(event).public_name == expected

    def test_preselect_adds_script(self, env):
        organizer, event, _, _ = env
        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            assert "<script" not in provider.payment_form_render(_make_request(event))
            event.settings.set("payment_sumup_checkout_preselect", True)
            assert "preselect.js" in provider.payment_form_render(_make_request(event))
            assert "<script" not in provider.checkout_confirm_render(_make_request(event))

    @pytest.mark.parametrize(
        ("live_cached", "sandbox_cached", "expected"),
        [
            ("", "", ["card", "apple_pay", "google_pay", "paypal"]),
            ("card,paypal,blik", "", ["card", "apple_pay", "google_pay", "paypal", "blik"]),
            (
                "card,blik",
                "blik,ideal",
                ["card", "apple_pay", "google_pay", "paypal", "blik", "ideal"],
            ),
        ],
        ids=["defaults", "live-extra", "live-and-sandbox-dedup"],
    )
    def test_payment_method_choices_include_other_sumup_methods(
        self, env, live_cached, sandbox_cached, expected
    ):
        organizer, event, _, _ = env
        with scope(organizer=organizer):
            event.settings.set("payment_sumup_checkout_cached_methods", live_cached)
            event.settings.set("payment_sumup_checkout_sandbox_cached_methods", sandbox_cached)
            field = SumUpCheckout(event).settings_form_fields["payment_methods"]
            assert [value for value, _label in field.choices] == expected

    @pytest.mark.parametrize("selected", [["card", "apple_pay"], []], ids=["subset", "clear"])
    def test_payment_methods_provider_form_round_trip(self, env, selected):
        organizer, event, _, _ = env
        with scope(organizer=organizer):
            event.settings.set("payment_sumup_checkout_payment_methods", ["card"])
            provider = SumUpCheckout(event)
            prefix = provider.settings.get_prefix()

            def build_form(data=None):
                form = ProviderForm(obj=event, settingspref=prefix, data=data)
                form.fields = OrderedDict(
                    (f"{prefix}{k}", v) for k, v in provider.settings_form_fields.items()
                )
                form.prepare_fields()
                return form

            post = QueryDict(mutable=True)
            post.setlist(f"{prefix}payment_methods", selected)
            form = build_form(data=post)
            assert form.is_valid()
            form.save()

            reloaded = build_form()
            assert reloaded.initial[f"{prefix}payment_methods"] == selected
            assert str(reloaded[f"{prefix}payment_methods"]).count("checked") == len(selected)

    def test_pretix_cfg_override_hides_db_key(self, env, settings):
        organizer, event, _, _ = env
        cfg = configparser.ConfigParser()
        cfg.add_section("sumup_checkout")
        cfg.set("sumup_checkout", "api_key", "sup_sk_from_sops")
        cfg.set("sumup_checkout", "merchant_code", "M_CFG_01")

        with scope(organizer=organizer), patch.object(settings, "CONFIG_FILE", cfg):
            provider = SumUpCheckout(event)
            fields = provider.settings_form_fields
            assert "api_key" not in fields
            assert "merchant_code" not in fields
            assert "sandbox_api_key" in fields
            assert provider.get_credentials(sandbox=False) == ("sup_sk_from_sops", "M_CFG_01")

    @responses.activate
    def test_pretix_cfg_invalid_key_routes_error_to_non_field_errors(self, env, settings):
        organizer, event, _, _ = env
        cfg = configparser.ConfigParser()
        cfg.add_section("sumup_checkout")
        cfg.set("sumup_checkout", "api_key", "sup_sk_bad_server_key")
        cfg.set("sumup_checkout", "merchant_code", "M_CFG_01")
        responses.get(
            f"{BASE_URL}/v0.1/memberships",
            status=401,
            json={"message": "Unauthorized"},
        )

        with scope(organizer=organizer), patch.object(settings, "CONFIG_FILE", cfg):
            provider = SumUpCheckout(event)
            with pytest.raises(ValidationError) as exc:
                provider.settings_form_clean({"payment_sumup_checkout__enabled": True})
            assert "__all__" in exc.value.message_dict

    def test_enabling_without_any_credentials_rejected(self, env):
        organizer, event, _, _ = env
        with scope(organizer=organizer):
            event.settings.set("payment_sumup_checkout_api_key", "")
            event.settings.set("payment_sumup_checkout_sandbox_api_key", "")
            provider = SumUpCheckout(event)
            with pytest.raises(ValidationError):
                provider.settings_form_clean(
                    {
                        "payment_sumup_checkout__enabled": True,
                        "payment_sumup_checkout_api_key": "",
                        "payment_sumup_checkout_sandbox_api_key": "",
                    }
                )

    @responses.activate
    def test_settings_clean_autodetects_sandbox_merchant_and_ignores_live_membership(
        self, env, load_fixture_text
    ):
        organizer, event, _, _ = env
        responses.get(
            f"{BASE_URL}/v0.1/memberships",
            body=load_fixture_text("memberships_sandbox"),
            status=200,
            content_type="application/json",
        )
        responses.get(
            f"{BASE_URL}/v1/merchants/M_SANDBOX_01",
            body=load_fixture_text("merchant_sandbox"),
            status=200,
            content_type="application/json",
        )
        responses.get(
            f"{BASE_URL}/v0.1/merchants/M_SANDBOX_01/payment-methods",
            body=load_fixture_text("payment_methods_sandbox"),
            status=200,
            content_type="application/json",
        )

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            cleaned = provider.settings_form_clean(
                {
                    "payment_sumup_checkout__enabled": True,
                    "payment_sumup_checkout_api_key": "",
                    "payment_sumup_checkout_sandbox_api_key": SECRET_REDACTED,
                    "payment_sumup_checkout_sandbox_merchant_code": "",
                }
            )
            assert cleaned["payment_sumup_checkout_sandbox_merchant_code"] == "M_SANDBOX_01"
            assert provider.settings.get("sandbox_merchant_name") == "ticket-test"
            assert provider.settings.get("sandbox_cached_methods") == "card"

    @responses.activate
    def test_settings_clean_rejects_live_key_in_sandbox_field(self, env, load_fixture):
        organizer, event, _, _ = env
        merchant = load_fixture("merchant_sandbox")
        merchant.pop("sandbox", None)

        responses.get(
            f"{BASE_URL}/v0.1/memberships",
            json={
                "items": [
                    {
                        "type": "merchant",
                        "resource": {
                            "id": "M_LIVE_01",
                            "attributes": {"merchant_code": "M_LIVE_01", "is_test_account": True},
                        },
                    }
                ]
            },
            status=200,
        )
        responses.get(f"{BASE_URL}/v1/merchants/M_LIVE_01", json=merchant, status=200)

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            with pytest.raises(ValidationError) as exc:
                provider.settings_form_clean(
                    {
                        "payment_sumup_checkout__enabled": True,
                        "payment_sumup_checkout_api_key": "",
                        "payment_sumup_checkout_sandbox_api_key": "sup_sk_live_oops",
                        "payment_sumup_checkout_sandbox_merchant_code": "M_LIVE_01",
                    }
                )
            assert "payment_sumup_checkout_sandbox_api_key" in exc.value.message_dict

    @responses.activate
    def test_settings_clean_rejects_multiple_matching_merchants(self, env):
        organizer, event, _, _ = env
        responses.get(
            f"{BASE_URL}/v0.1/memberships",
            json={
                "items": [
                    {"type": "merchant", "resource": {"attributes": {"merchant_code": "M_1"}}},
                    {"type": "merchant", "resource": {"attributes": {"merchant_code": "M_2"}}},
                ]
            },
            status=200,
        )

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            with pytest.raises(ValidationError) as exc:
                provider.settings_form_clean(
                    {
                        "payment_sumup_checkout__enabled": True,
                        "payment_sumup_checkout_api_key": "sup_sk_multi",
                        "payment_sumup_checkout_merchant_code": "",
                        "payment_sumup_checkout_sandbox_api_key": "",
                    }
                )
            msg = str(exc.value.message_dict["payment_sumup_checkout_merchant_code"])
            assert "M_1" in msg and "M_2" in msg

    @responses.activate
    def test_settings_clean_rejects_currency_mismatch(self, env, load_fixture, load_fixture_text):
        organizer, event, _, _ = env
        merchant = load_fixture("merchant_sandbox")
        merchant["default_currency"] = "USD"
        responses.get(
            f"{BASE_URL}/v0.1/memberships",
            body=load_fixture_text("memberships_sandbox"),
            status=200,
            content_type="application/json",
        )
        responses.get(f"{BASE_URL}/v1/merchants/M_SANDBOX_01", json=merchant, status=200)

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            with pytest.raises(ValidationError) as exc:
                provider.settings_form_clean(
                    {
                        "payment_sumup_checkout__enabled": True,
                        "payment_sumup_checkout_api_key": "",
                        "payment_sumup_checkout_sandbox_api_key": "sup_sk_sbx",
                        "payment_sumup_checkout_sandbox_merchant_code": "M_SANDBOX_01",
                    }
                )
            assert "payment_sumup_checkout_sandbox_merchant_code" in exc.value.message_dict

    def test_google_pay_merchant_id_length_validation(self, env):
        organizer, event, _, _ = env
        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            with pytest.raises(ValidationError):
                provider.settings_form_clean(
                    {
                        "payment_sumup_checkout__enabled": False,
                        "payment_sumup_checkout_google_pay_merchant_id": "short",
                    }
                )

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (
                "Example.org\r\n www.example.org \n example.org\n",
                "example.org\nwww.example.org",
            ),
            ("xn--bcher-kva.de", "xn--bcher-kva.de"),
            ("", ""),
            (None, ""),
        ],
    )
    def test_apple_pay_domains_are_normalized(self, env, value, expected):
        organizer, event, _, _ = env
        field = "payment_sumup_checkout_apple_pay_domains"
        with scope(organizer=organizer):
            data = SumUpCheckout(event).settings_form_clean({field: value})
        assert data[field] == expected

    @pytest.mark.parametrize(
        "value",
        [
            "https://example.org",
            "example.org/shop",
            "a.org,b.org",
            "example.org.",
            "bücher.de",
        ],
    )
    def test_apple_pay_domains_reject_other_input(self, env, value):
        organizer, event, _, _ = env
        field = "payment_sumup_checkout_apple_pay_domains"
        with scope(organizer=organizer), pytest.raises(ValidationError) as exc:
            SumUpCheckout(event).settings_form_clean({field: value})
        assert field in exc.value.message_dict


class TestProviderAvailabilityAndExecution:
    def test_order_change_allowed_uses_order_testmode(self, env, make_order_and_payment):
        organizer, event, _, _ = env
        with scope(organizer=organizer):
            event.testmode = False
            event.save()
            event.settings.set("payment_sumup_checkout_sandbox_api_key", "")
            event.settings.set("payment_sumup_checkout_sandbox_merchant_code", "")

            test_order, _ = make_order_and_payment(testmode=True)
            live_order, _ = make_order_and_payment(testmode=False)
            provider = SumUpCheckout(event)

            assert provider.is_allowed(_make_request(event)) is True
            assert provider.order_change_allowed(live_order) is True
            assert provider.order_change_allowed(test_order) is False

    @pytest.mark.parametrize(
        ("mode", "iframe_session", "expected"),
        [
            ("widget", False, "/sumup/pay/"),
            ("widget", True, "/sumup/pay/"),
            ("hosted", False, "https://checkout.sumup.com/pay/c-fff69ac9"),
            ("hosted", True, "framebreak=true"),
        ],
    )
    @responses.activate
    def test_execute_payment_only_hosted_mode_leaves_iframe(
        self, env, make_order_and_payment, load_fixture_text, mode, iframe_session, expected
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(state=OrderPayment.PAYMENT_STATE_CREATED)
        responses.post(
            f"{BASE_URL}/v0.1/checkouts",
            body=load_fixture_text("checkout_created_pending"),
            status=201,
            content_type="application/json",
        )

        with scope(organizer=organizer):
            event.settings.set("payment_sumup_checkout_mode", mode)
            request = _make_request(event, iframe_session=iframe_session)
            assert expected in SumUpCheckout(event).execute_payment(request, payment)
            payment.refresh_from_db()

        assert payment.state == OrderPayment.PAYMENT_STATE_PENDING
        assert payment.info_data["checkout_id"] == "fff69ac9-fbdb-411d-a089-04b4a5aba784"
        sent = json.loads(responses.calls[0].request.body)
        assert sent["hosted_checkout"] == {"enabled": True}
        assert "redirect_url" in sent

    @responses.activate
    def test_execute_payment_409_duplicate_reuses_pending(
        self, env, make_order_and_payment, load_fixture
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(state=OrderPayment.PAYMENT_STATE_CREATED)
        existing = load_fixture("checkout_created_pending")
        existing["valid_until"] = (now() + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

        responses.post(
            f"{BASE_URL}/v0.1/checkouts",
            json={"error_code": "DUPLICATED_CHECKOUT", "message": "Already exists"},
            status=409,
        )
        responses.get(f"{BASE_URL}/v0.1/checkouts", json=[existing], status=200)

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            url = provider.execute_payment(_make_request(event), payment)
            assert "/sumup/pay/" in url
            assert payment.info_data["checkout_id"] == existing["id"]

    @responses.activate
    def test_execute_payment_403_not_allowed_fails_silently(self, env, make_order_and_payment):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(state=OrderPayment.PAYMENT_STATE_CREATED)
        responses.post(
            f"{BASE_URL}/v0.1/checkouts",
            status=403,
            json={"error_code": "checkout_payments_not_allowed", "message": "Not enabled"},
        )
        with scope(organizer=organizer):
            with pytest.raises(PaymentException):
                SumUpCheckout(event).execute_payment(_make_request(event), payment)
            payment.refresh_from_db()
            assert payment.state == OrderPayment.PAYMENT_STATE_FAILED
            assert (
                order.all_logentries()
                .filter(action_type="pretix_sumup_checkout.checkout_error")
                .exists()
            )

    @pytest.mark.parametrize(
        ("mode", "state", "expected"),
        [
            ("widget", OrderPayment.PAYMENT_STATE_PENDING, 'href="/testorg/testevent/sumup/pay/'),
            ("hosted", OrderPayment.PAYMENT_STATE_PENDING, "framebreak=true"),
            ("widget", OrderPayment.PAYMENT_STATE_FAILED, "Your SumUp payment failed."),
        ],
    )
    def test_payment_pending_render_in_iframe(
        self, env, make_order_and_payment, mode, state, expected
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(
            state=state,
            info={
                "checkout_id": "chk-iframe",
                "mode": mode,
                "hosted_checkout_url": "https://checkout.sumup.com/pay/c-chk-iframe",
                "valid_until": (now() + timedelta(minutes=20)).isoformat(),
            },
        )
        with scope(organizer=organizer):
            html = SumUpCheckout(event).payment_pending_render(
                _make_request(event, iframe_session=True), payment
            )
            assert expected in html
            assert ("Continue payment" in html) is (state == OrderPayment.PAYMENT_STATE_PENDING)

    @pytest.mark.parametrize(
        ("status", "expected"), [("FAILED", "payment failed"), ("EXPIRED", "session has expired")]
    )
    def test_payment_pending_render_after_expiry(
        self, env, make_order_and_payment, status, expected
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_FAILED,
            info={"status": status, "valid_until": (now() - timedelta(minutes=5)).isoformat()},
        )
        with scope(organizer=organizer):
            html = SumUpCheckout(event).payment_pending_render(_make_request(event), payment)
            assert expected in html


class TestProviderCancelRefundAndHygiene:
    @responses.activate
    def test_cancel_payment_fails_closed_on_500(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "23b2bca5-c5c4-480a-807f-ed6b0b3bc36f"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/23b2bca5-c5c4-480a-807f-ed6b0b3bc36f",
            body=load_fixture_text("checkout_created_pending"),
            status=200,
            content_type="application/json",
        )
        responses.delete(
            f"{BASE_URL}/v0.1/checkouts/23b2bca5-c5c4-480a-807f-ed6b0b3bc36f",
            status=500,
            body="Server Error",
        )

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            with pytest.raises(PaymentException):
                provider.cancel_payment(payment)
            payment.refresh_from_db()
            assert payment.state == OrderPayment.PAYMENT_STATE_PENDING

    @responses.activate
    def test_cancel_payment_tolerates_409_already_expired(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-exp"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-exp",
            body=load_fixture_text("checkout_created_pending"),
            status=200,
            content_type="application/json",
        )
        responses.delete(
            f"{BASE_URL}/v0.1/checkouts/chk-exp",
            body=load_fixture_text("error_delete_already_expired"),
            status=409,
            content_type="application/json",
        )

        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            provider.cancel_payment(payment)
            payment.refresh_from_db()
            assert payment.state == OrderPayment.PAYMENT_STATE_CANCELED

    @responses.activate
    def test_cancel_payment_inside_atomic_blocks_paid_and_wraps_outage(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        _, payment = make_order_and_payment(
            state=OrderPayment.PAYMENT_STATE_PENDING,
            info={"checkout_id": "chk-paid"},
        )
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-paid",
            body=load_fixture_text("checkout_paid"),
            status=200,
            content_type="application/json",
        )
        with (
            scope(organizer=organizer),
            transaction.atomic(),
            pytest.raises(PaymentException, match="already been completed"),
        ):
            SumUpCheckout(event).cancel_payment(payment)

        # Unreachable SumUp raises PaymentException, never raw SumUpError
        responses.reset()
        responses.get(f"{BASE_URL}/v0.1/checkouts/chk-paid", status=503, body="Down")
        responses.get(f"{BASE_URL}/v0.1/checkouts/chk-paid", status=503, body="Down")
        with (
            scope(organizer=organizer),
            transaction.atomic(),
            pytest.raises(PaymentException, match="not canceled"),
        ):
            SumUpCheckout(event).cancel_payment(payment)

    @responses.activate
    def test_execute_refund_success_stores_refund_id(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={"transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e"},
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_paid"),
            status=200,
            content_type="application/json",
        )
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/acf9caea-64b7-4f60-9eb7-811025fb752e/refunds",
            body=load_fixture_text("refund_201"),
            status=201,
            content_type="application/json",
        )

        with scope(organizer=organizer):
            refund = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_CREATED,
                amount=Decimal("4.00"),
                provider="sumup_checkout",
            )
            SumUpCheckout(event).execute_refund(refund)
            assert refund.state == OrderRefund.REFUND_STATE_DONE
            assert refund.info_data["refund_id"] == "07cb68a3-81e5-499d-959a-29d6c98d3132"

    @responses.activate
    def test_execute_refund_4xx_commits_failed_before_raising(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={"transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e"},
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_full_refund"),
            status=200,
            content_type="application/json",
        )
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/acf9caea-64b7-4f60-9eb7-811025fb752e/refunds",
            body=load_fixture_text("error_over_refund"),
            status=400,
            content_type="application/json",
        )

        with scope(organizer=organizer):
            refund = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_CREATED,
                amount=Decimal("1.00"),
                provider="sumup_checkout",
            )
            with pytest.raises(PaymentException, match="Invalid amount"):
                SumUpCheckout(event).execute_refund(refund)
            refund.refresh_from_db()
            assert refund.state == OrderRefund.REFUND_STATE_FAILED
            assert refund.info_data["error_code"] == "max_amount"

    @responses.activate
    def test_execute_refund_timeout_leaves_transit_when_unreachable(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={"transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e"},
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_paid"),
            status=200,
            content_type="application/json",
        )
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/acf9caea-64b7-4f60-9eb7-811025fb752e/refunds",
            body=requests.Timeout("timed out"),
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=requests.Timeout("still down"),
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=requests.Timeout("still down"),
        )

        with scope(organizer=organizer):
            refund = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_CREATED,
                amount=Decimal("4.00"),
                provider="sumup_checkout",
            )
            SumUpCheckout(event).execute_refund(refund)
            # Caller must observe TRANSIT on the in-memory refund without refreshing.
            assert refund.state == OrderRefund.REFUND_STATE_TRANSIT
            assert refund.info_data["refunded_before"] == "0.00"

            # Sibling refund while one is in TRANSIT must be rejected.
            sibling = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_CREATED,
                amount=Decimal("1.00"),
                provider="sumup_checkout",
            )
            with pytest.raises(PaymentException, match="already in progress"):
                SumUpCheckout(event).execute_refund(sibling)

    @responses.activate
    def test_execute_refund_timeout_recovers_when_sumup_settled(
        self, env, make_order_and_payment, load_fixture_text
    ):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            amount=Decimal("10.00"),
            state=OrderPayment.PAYMENT_STATE_CONFIRMED,
            order_status=Order.STATUS_PAID,
            info={"transaction_id": "acf9caea-64b7-4f60-9eb7-811025fb752e"},
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_paid"),
            status=200,
            content_type="application/json",
        )
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/acf9caea-64b7-4f60-9eb7-811025fb752e/refunds",
            body=requests.Timeout("timed out"),
        )
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_partial_refund"),
            status=200,
            content_type="application/json",
        )
        with scope(organizer=organizer):
            refund = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_CREATED,
                amount=Decimal("4.00"),
                provider="sumup_checkout",
            )
            SumUpCheckout(event).execute_refund(refund)
            assert refund.state == OrderRefund.REFUND_STATE_DONE

    def test_shred_and_accounting_ids(self, env, make_order_and_payment):
        organizer, event, _, _ = env
        order, payment = make_order_and_payment(
            info={
                "checkout_id": "chk-1",
                "reference": "pretix-ABC-P1",
                "transaction_id": "txn-1",
                "transaction_code": "TAAA7746TYK",
                "amount": "10.00",
                "currency": "EUR",
                "sandbox": True,
                "payer_email": "secret@example.com",
                "error": "sensitive trace",
            }
        )
        with scope(organizer=organizer):
            provider = SumUpCheckout(event)
            assert provider.matching_id(payment) == "TAAA7746TYK"
            assert provider.api_payment_details(payment)["transaction_code"] == "TAAA7746TYK"

            provider.shred_payment_info(payment)
            payment.refresh_from_db()
            assert payment.info_data["_shredded"] is True
            assert payment.info_data["transaction_code"] == "TAAA7746TYK"
            assert "payer_email" not in payment.info_data
            assert "error" not in payment.info_data

            refund = order.refunds.create(
                payment=payment,
                source=OrderRefund.REFUND_SOURCE_ADMIN,
                state=OrderRefund.REFUND_STATE_DONE,
                amount=Decimal("4.00"),
                provider="sumup_checkout",
                info=json.dumps(
                    {
                        "refund_id": "ref-123",
                        "transaction_id": "txn-1",
                        "amount": "4.00",
                        "error": "strip me",
                    }
                ),
            )
            provider.shred_payment_info(refund)
            refund.refresh_from_db()
            assert refund.info_data["_shredded"] is True
            assert provider.refund_matching_id(refund) == "ref-123"
            assert "error" not in refund.info_data
