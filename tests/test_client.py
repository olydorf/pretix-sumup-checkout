from __future__ import annotations

import json
from decimal import Decimal

import pytest
import requests
import responses

from pretix_sumup_checkout import __version__
from pretix_sumup_checkout.client import (
    BASE_URL,
    SumUpClient,
    SumUpError,
    parse_error_body,
    to_major_float,
    to_minor,
)


@pytest.fixture
def client() -> SumUpClient:
    return SumUpClient("sup_sk_test_secret", retry_backoff=0)


class TestMoneyHelpers:
    @pytest.mark.parametrize(
        ("amount", "currency", "expected"),
        [
            (Decimal("10.00"), "EUR", 1000),
            (Decimal("0.10"), "EUR", 10),
            (Decimal("19.99"), "USD", 1999),
            (Decimal("1000000.01"), "EUR", 100000001),
            (Decimal("1500"), "CLP", 1500),
            (Decimal("4.00"), "GBP", 400),
        ],
    )
    def test_to_minor(self, amount, currency, expected):
        assert to_minor(amount, currency) == expected

    def test_to_minor_rejects_excess_precision(self):
        with pytest.raises(ValueError, match="precision"):
            to_minor(Decimal("1.005"), "EUR")

    def test_to_minor_rejects_retired_and_unknown_currencies(self):
        with pytest.raises(ValueError, match="Unsupported"):
            to_minor(Decimal("1.00"), "HRK")
        with pytest.raises(ValueError, match="Unsupported"):
            to_minor(Decimal("1.00"), "JPY")

    @pytest.mark.parametrize(
        ("amount", "currency", "expected_json"),
        [
            (Decimal("0.10"), "EUR", '{"amount": 0.1}'),
            (Decimal("19.99"), "EUR", '{"amount": 19.99}'),
            (Decimal("1000000.01"), "EUR", '{"amount": 1000000.01}'),
            (Decimal("1500"), "CLP", '{"amount": 1500.0}'),
        ],
    )
    def test_awkward_float_serialization(self, amount, currency, expected_json):
        assert json.dumps({"amount": to_major_float(amount, currency)}) == expected_json

    def test_to_major_float_rejects_excess_precision(self):
        with pytest.raises(ValueError, match="precision"):
            to_major_float(Decimal("1.005"), "EUR")


class TestErrorParsing:
    def test_v01_object_error(self, load_fixture):
        body = load_fixture("error_delete_already_expired")
        code, msg = parse_error_body(body, "fallback")
        assert code == "CHECKOUT_EXPIRED"
        assert msg == "Checkout is expired"

    def test_v01_list_error(self):
        body = [{"error_code": "INVALID", "message": "Bad field"}]
        assert parse_error_body(body, "fallback") == ("INVALID", "Bad field")

    def test_v10_rfc9457_problem_details(self, load_fixture):
        body = load_fixture("error_over_refund")
        code, msg = parse_error_body(body, "fallback")
        assert code == "max_amount"
        assert msg == "Invalid amount."


class TestSumUpClientRequests:
    @responses.activate
    def test_headers_and_decimal_decoding(self, client, load_fixture_text):
        responses.get(
            f"{BASE_URL}/v2.1/merchants/M_SANDBOX_01/transactions",
            body=load_fixture_text("transaction_partial_refund"),
            status=200,
            content_type="application/json",
        )
        txn = client.get_transaction("M_SANDBOX_01", "acf9caea-64b7-4f60-9eb7-811025fb752e")
        assert isinstance(txn["amount"], Decimal)
        assert txn["amount"] == Decimal("10.0")
        assert txn["transaction_events"][1]["amount"] == Decimal("4.0")

        req = responses.calls[0].request
        assert req.headers["Authorization"] == "Bearer sup_sk_test_secret"
        assert req.headers["User-Agent"] == f"pretix-sumup-checkout/{__version__}"
        assert req.headers["Accept"] == "application/json"

    @responses.activate
    def test_create_checkout_accepts_201(self, client, load_fixture_text):
        responses.post(
            f"{BASE_URL}/v0.1/checkouts",
            body=load_fixture_text("checkout_created_pending"),
            status=201,
            content_type="application/json",
        )
        res = client.create_checkout({"amount": 10.0, "currency": "EUR"})
        assert res["status"] == "PENDING"
        assert res["hosted_checkout_url"].startswith("https://checkout.sumup.com/")

    @responses.activate
    def test_refund_201_body_parsed(self, client, load_fixture_text):
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/txn-1/refunds",
            body=load_fixture_text("refund_201"),
            status=201,
            content_type="application/json",
        )
        res = client.refund_payment("M_SANDBOX_01", "txn-1", 400)
        assert res["id"] == "07cb68a3-81e5-499d-959a-29d6c98d3132"
        assert json.loads(responses.calls[0].request.body) == {"amount": 400}

    @responses.activate
    def test_refund_empty_204_body(self, client):
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/txn-1/refunds",
            body="",
            status=204,
        )
        assert client.refund_payment("M_SANDBOX_01", "txn-1", 400) == {}

    @responses.activate
    def test_get_retries_once_on_503(self, client, load_fixture_text):
        responses.get(f"{BASE_URL}/v0.1/memberships", status=503, body="Service Unavailable")
        responses.get(
            f"{BASE_URL}/v0.1/memberships",
            status=200,
            body=load_fixture_text("memberships_sandbox"),
            content_type="application/json",
        )
        data = client.list_memberships()
        assert len(data["items"]) == 2
        assert len(responses.calls) == 2

    @responses.activate
    def test_post_never_retries_on_503_or_timeout(self, client):
        responses.post(f"{BASE_URL}/v0.1/checkouts", status=503, body="Down")
        with pytest.raises(SumUpError) as exc:
            client.create_checkout({"amount": 10.0})
        assert exc.value.status == 503
        assert exc.value.is_ambiguous is True
        assert len(responses.calls) == 1

    @responses.activate
    def test_timeout_raises_ambiguous_sumup_error(self, client):
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/txn-1/refunds",
            body=requests.Timeout("read timed out"),
        )
        with pytest.raises(SumUpError) as exc:
            client.refund_payment("M_SANDBOX_01", "txn-1", 400)
        assert exc.value.status is None
        assert exc.value.code == "network_error"
        assert exc.value.is_ambiguous is True
        assert len(responses.calls) == 1

    @responses.activate
    def test_over_refund_400_raises_non_ambiguous_rfc9457_error(self, client, load_fixture_text):
        responses.post(
            f"{BASE_URL}/v1.0/merchants/M_SANDBOX_01/payments/txn-1/refunds",
            status=400,
            body=load_fixture_text("error_over_refund"),
            content_type="application/json",
        )
        with pytest.raises(SumUpError) as exc:
            client.refund_payment("M_SANDBOX_01", "txn-1", 100)
        assert exc.value.status == 400
        assert exc.value.code == "max_amount"
        assert exc.value.message == "Invalid amount."
        assert exc.value.is_ambiguous is False

    @responses.activate
    def test_api_key_never_logged(self, client, caplog):
        responses.get(
            f"{BASE_URL}/v0.1/checkouts/chk-1",
            status=401,
            json={"message": "Unauthorized"},
        )
        with caplog.at_level("WARNING"), pytest.raises(SumUpError):
            client.get_checkout("chk-1")
        assert "sup_sk_test_secret" not in caplog.text
