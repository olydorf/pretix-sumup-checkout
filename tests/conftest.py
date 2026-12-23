from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.utils.timezone import now
from django_scopes import scope
from pretix.base.models import Event, Item, Order, OrderPayment, OrderPosition, Organizer, Quota

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "sumup"


@pytest.fixture
def load_fixture():
    """Load a scrubbed SumUp sandbox JSON fixture by filename (without .json)."""

    def _load(name: str) -> Any:
        path = FIXTURES_DIR / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    return _load


@pytest.fixture
def load_fixture_text():
    """Load raw JSON text of a scrubbed SumUp sandbox fixture."""

    def _load(name: str) -> str:
        return (FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8")

    return _load


@pytest.fixture
def pretix_paypal(env):
    """Enable pretix's own PayPal provider next to SumUp."""
    _, event, _, _ = env
    event.plugins = "pretix_sumup_checkout,pretix.plugins.paypal2"
    event.save()
    event.settings.set("payment_paypal__enabled", True)
    event.settings.set("payment_paypal_endpoint", "sandbox")
    event.settings.set("payment_paypal_client_id", "c" * 80)
    event.settings.set("payment_paypal_secret", "s" * 80)


@pytest.fixture
def env(db):
    """Create a minimal organizer, event, item, and quota inside django_scopes."""
    organizer = Organizer.objects.create(name="Test Org", slug="testorg")
    with scope(organizer=organizer):
        event = Event.objects.create(
            organizer=organizer,
            name="Test Event",
            slug="testevent",
            date_from=now() + timedelta(days=30),
            currency="EUR",
            live=True,
            plugins="pretix_sumup_checkout",
        )
        event.settings.set("payment_sumup_checkout__enabled", True)
        event.settings.set("payment_sumup_checkout_api_key", "sup_sk_live_test")
        event.settings.set("payment_sumup_checkout_merchant_code", "M_LIVE_01")
        event.settings.set("payment_sumup_checkout_sandbox_api_key", "sup_sk_sandbox_test")
        event.settings.set("payment_sumup_checkout_sandbox_merchant_code", "M_SANDBOX_01")

        item = Item.objects.create(event=event, name="Ticket", default_price=Decimal("10.00"))
        quota = Quota.objects.create(event=event, name="Main", size=10)
        quota.items.add(item)
        yield organizer, event, item, quota


@pytest.fixture
def make_order_and_payment(env):
    """Factory creating an Order + OrderPosition + OrderPayment for SumUp tests."""
    organizer, event, item, quota = env

    def _make(
        *,
        amount: Decimal = Decimal("10.00"),
        state: str = OrderPayment.PAYMENT_STATE_PENDING,
        order_status: str = Order.STATUS_PENDING,
        testmode: bool = True,
        info: dict[str, Any] | None = None,
        code: str | None = None,
    ) -> tuple[Order, OrderPayment]:
        with scope(organizer=organizer):
            order_kwargs: dict[str, Any] = {
                "event": event,
                "status": order_status,
                "email": "buyer@example.com",
                "datetime": now(),
                "expires": now() + timedelta(days=7),
                "total": amount,
                "testmode": testmode,
                "sales_channel": organizer.sales_channels.get(identifier="web"),
            }
            if code:
                order_kwargs["code"] = code
            order = Order.objects.create(**order_kwargs)
            OrderPosition.objects.create(order=order, item=item, price=amount)
            payment = order.payments.create(
                amount=amount,
                provider="sumup_checkout",
                state=state,
                info=json.dumps(info or {}),
            )
            return order, payment

    return _make
