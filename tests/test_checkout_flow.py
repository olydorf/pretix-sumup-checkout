from __future__ import annotations

from decimal import Decimal

import pytest
from django_scopes import scope
from pretix.base.models import Order, User

CHECKOUT = "/testorg/testevent/checkout"


@pytest.fixture
def buyer(client, env):
    """A client with one ticket in the cart that has completed the questions step."""
    _, _, item, _ = env
    client.post("/testorg/testevent/cart/add", {f"item_{item.pk}": "1"}, follow=True)
    return client


def _enable_bank_transfer(event):
    event.organizer.plugins = "pretix.plugins.banktransfer"
    event.organizer.save()
    event.plugins = "pretix_sumup_checkout,pretix.plugins.banktransfer"
    event.save()
    event.settings.set("payment_banktransfer__enabled", True)
    assert "banktransfer" in event.get_payment_providers()


def _after_questions(client) -> str:
    response = client.post(f"{CHECKOUT}/questions/", {"email": "buyer@example.com"})
    assert response.status_code == 302, response.content.decode()[:2000]
    return response["Location"]


def _confirm_page(client) -> tuple[list[str], str]:
    response = client.get(f"{CHECKOUT}/confirm/")
    assert response.status_code == 200
    return [p["provider"] for p, _ in response.context["payments"]], response.content.decode()


class TestSkippedPaymentStep:
    def test_skipped_when_sumup_is_the_only_choice(self, env, buyer):
        _, event, _, _ = env
        event.settings.set("payment_sumup_checkout__fee_abs", Decimal("1.50"))

        assert "/checkout/confirm/" in _after_questions(buyer)
        assert "/checkout/confirm/" in buyer.get(f"{CHECKOUT}/payment/")["Location"]
        providers, page = _confirm_page(buyer)
        assert providers == ["sumup_checkout"]
        assert "11.50" in page

    def test_shown_when_another_method_is_available(self, env, buyer):
        _, event, _, _ = env
        _enable_bank_transfer(event)
        assert "/checkout/payment/" in _after_questions(buyer)

    def test_skipped_when_other_method_does_not_allow_this_total(self, env, buyer):
        _, event, _, _ = env
        _enable_bank_transfer(event)
        event.settings.set("payment_banktransfer__total_min", Decimal("50.00"))
        assert "/checkout/confirm/" in _after_questions(buyer)

    def test_shown_when_gift_cards_can_be_redeemed(self, env, buyer):
        organizer, _, _, _ = env
        organizer.issued_gift_cards.create(currency="EUR")
        assert "/checkout/payment/" in _after_questions(buyer)

    def test_shown_when_payment_can_be_postponed(self, env, buyer):
        _, event, _, _ = env
        event.settings.set("payment_choice_postpone_allowed_channels", ["web"])
        assert "/checkout/payment/" in _after_questions(buyer)

    def test_free_order_is_not_routed_to_sumup(self, client, env):
        organizer, event, item, _ = env
        with scope(organizer=organizer):
            item.default_price = Decimal("0.00")
            item.save()
        client.post("/testorg/testevent/cart/add", {f"item_{item.pk}": "1"}, follow=True)
        assert "/checkout/confirm/" in _after_questions(client)
        client.post(f"{CHECKOUT}/confirm/", follow=True)
        with scope(organizer=organizer):
            order = event.orders.get()
            assert order.status == Order.STATUS_PAID
            assert [p.provider for p in order.payments.all()] == ["free"]


class TestPaymentChoice:
    SCRIPT = "pretix_sumup_checkout/preselect"

    def test_paypal_is_listed_last_and_nothing_is_preselected(self, pretix_paypal, buyer):
        assert "/checkout/payment/" in _after_questions(buyer)
        response = buyer.get(f"{CHECKOUT}/payment/")
        shown = [p["provider"].identifier for p in response.context["providers"]]
        assert shown == ["sumup_checkout", "paypal"]
        assert self.SCRIPT not in response.content.decode()

    def test_preselect_script_is_added_when_enabled(self, env, pretix_paypal, buyer):
        _, event, _, _ = env
        event.settings.set("payment_sumup_checkout_preselect", True)
        _after_questions(buyer)
        page = buyer.get(f"{CHECKOUT}/payment/").content.decode()
        assert page.count(self.SCRIPT) == 1
        assert "&lt;script" not in page


def test_provider_stays_listed_in_payment_settings(client, env):
    organizer, _, _, _ = env
    user = User.objects.create_user("admin@example.com", "admin")
    team = organizer.teams.create(name="Admins", all_events=True, all_event_permissions=True)
    team.members.add(user)
    client.force_login(user)
    response = client.get("/control/event/testorg/testevent/settings/payment")
    assert response.status_code == 200
    assert "sumup_checkout" in [p.identifier for p in response.context["providers"]]
