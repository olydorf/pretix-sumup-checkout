"""Minimal SumUp REST client built on requests with Decimal money handling."""

from __future__ import annotations

import json
import logging
import time
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import requests
from babel.numbers import get_currency_precision

from . import __version__

logger = logging.getLogger(__name__)

BASE_URL = "https://api.sumup.com"
DEFAULT_TIMEOUT = (5, 15)
RETRYABLE_GET_STATUSES = frozenset({502, 503, 504})

# Active SumUp currencies; HRK is excluded as retired.
SUPPORTED_CURRENCIES = frozenset(
    {
        "BRL",
        "CHF",
        "CLP",
        "COP",
        "CZK",
        "DKK",
        "EUR",
        "GBP",
        "HUF",
        "NOK",
        "PLN",
        "RON",
        "SEK",
        "USD",
    }
)


class SumUpError(Exception):
    """Error raised when a SumUp API request fails or returns a non-2xx response."""

    def __init__(
        self,
        status: int | None,
        code: str | None,
        message: str,
        body: Any = None,
    ):
        self.status = status
        self.code = code
        self.message = message
        self.body = body
        super().__init__(f"SumUp API error ({status}, {code}): {message}")

    @property
    def is_ambiguous(self) -> bool:
        """True for network/timeout errors and 5xx where SumUp may have applied the request."""
        return self.status is None or self.status >= 500


def parse_error_body(body: Any, fallback_message: str) -> tuple[str | None, str]:
    """Extract (code, message) from SumUp's three error payload formats."""
    if isinstance(body, list) and body and isinstance(body[0], dict):
        body = body[0]

    if isinstance(body, dict):
        # v1.0 RFC-9457 problem details: prefer first item in errors[].
        errors = body.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            first = errors[0]
            code = first.get("code") or body.get("error_code") or body.get("title")
            msg = (
                first.get("detail")
                or first.get("message")
                or body.get("detail")
                or body.get("title")
                or fallback_message
            )
            return (str(code) if code is not None else None, str(msg))

        code = body.get("error_code") or body.get("code") or body.get("title")
        msg = (
            body.get("detail")
            or body.get("message")
            or body.get("error_message")
            or body.get("title")
            or fallback_message
        )
        return (str(code) if code is not None else None, str(msg))

    return (None, fallback_message)


def currency_precision(currency: str) -> int:
    code = currency.upper()
    if code not in SUPPORTED_CURRENCIES:
        raise ValueError(f"Unsupported SumUp currency: {currency}")
    return int(get_currency_precision(code))


def to_minor(amount: Decimal, currency: str) -> int:
    """Convert major-unit Decimal amount to integer minor units without silent rounding."""
    precision = currency_precision(currency)
    scaled = Decimal(amount) * (Decimal(10) ** precision)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"Amount {amount} exceeds precision {precision} for {currency}")
    return int(scaled)


def to_major_float(amount: Decimal, currency: str) -> float:
    """Serialize a major-unit Decimal for SumUp checkout JSON without silent rounding."""
    precision = currency_precision(currency)
    exponent = Decimal(10) ** -precision
    dec = Decimal(amount)
    quantized = dec.quantize(exponent)
    if dec != quantized:
        raise ValueError(f"Amount {amount} exceeds precision {precision} for {currency}")
    return float(quantized)


def _decode_json(text: str) -> Any:
    if not text or not text.strip():
        return {}
    return json.loads(text, parse_float=Decimal)


class SumUpClient:
    """Thin HTTP client for SumUp's current OpenAPI endpoints."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = BASE_URL,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        retry_backoff: float = 0.5,
    ):
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._retry_backoff = retry_backoff
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": f"pretix-sumup-checkout/{__version__}",
            }
        )

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> SumUpClient:
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        expected_statuses: tuple[int, ...] = (200,),
    ) -> Any:
        url = f"{self._base_url}{path}"
        # Only GET is safe to retry; POST/DELETE must not execute twice.
        attempts = 2 if method == "GET" else 1
        last_exc: SumUpError | None = None

        for attempt in range(attempts):
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                logger.warning("SumUp %s %s network error: %s", method, path, type(exc).__name__)
                last_exc = SumUpError(None, "network_error", str(exc))
                if attempt + 1 < attempts:
                    time.sleep(self._retry_backoff)
                    continue
                raise last_exc from exc

            if resp.status_code in expected_statuses:
                try:
                    return _decode_json(resp.text)
                except ValueError as exc:
                    raise SumUpError(
                        resp.status_code, "invalid_json", "Invalid JSON from SumUp", resp.text
                    ) from exc

            try:
                body = _decode_json(resp.text)
            except ValueError:
                body = resp.text

            code, msg = parse_error_body(body, resp.reason or f"HTTP {resp.status_code}")
            logger.warning(
                "SumUp %s %s failed: status=%s code=%s", method, path, resp.status_code, code
            )
            last_exc = SumUpError(resp.status_code, code, msg, body)
            if attempt + 1 < attempts and resp.status_code in RETRYABLE_GET_STATUSES:
                time.sleep(self._retry_backoff)
                continue
            raise last_exc

        raise last_exc  # pragma: no cover

    def list_memberships(self) -> dict[str, Any]:
        return self._request("GET", "/v0.1/memberships")

    def get_merchant(self, merchant_code: str) -> dict[str, Any]:
        code = quote(merchant_code, safe="")
        return self._request("GET", f"/v1/merchants/{code}")

    def list_payment_methods(self, merchant_code: str) -> dict[str, Any]:
        code = quote(merchant_code, safe="")
        return self._request("GET", f"/v0.1/merchants/{code}/payment-methods")

    def create_checkout(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v0.1/checkouts",
            json_body=payload,
            expected_statuses=(200, 201),
        )

    def get_checkout(self, checkout_id: str) -> dict[str, Any]:
        cid = quote(checkout_id, safe="")
        return self._request("GET", f"/v0.1/checkouts/{cid}")

    def find_checkouts(self, checkout_reference: str) -> list[dict[str, Any]]:
        result = self._request(
            "GET",
            "/v0.1/checkouts",
            params={"checkout_reference": checkout_reference},
        )
        return result if isinstance(result, list) else []

    def deactivate_checkout(self, checkout_id: str) -> dict[str, Any]:
        cid = quote(checkout_id, safe="")
        return self._request("DELETE", f"/v0.1/checkouts/{cid}")

    def get_transaction(self, merchant_code: str, transaction_id: str) -> dict[str, Any]:
        code = quote(merchant_code, safe="")
        return self._request(
            "GET",
            f"/v2.1/merchants/{code}/transactions",
            params={"id": transaction_id},
        )

    def refund_payment(
        self, merchant_code: str, transaction_id: str, amount_minor: int
    ) -> dict[str, Any]:
        code = quote(merchant_code, safe="")
        tid = quote(transaction_id, safe="")
        return self._request(
            "POST",
            f"/v1.0/merchants/{code}/payments/{tid}/refunds",
            json_body={"amount": int(amount_minor)},
            expected_statuses=(200, 201, 204),
        )
