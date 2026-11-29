"""Cashfree Payments webhooks -> RiskEvent.

Sources, read 2026-11-30:
https://www.cashfree.com/docs/payments/online/webhooks/signature-verification
https://www.cashfree.com/docs/payments/online/webhooks/overview
https://www.cashfree.com/docs/api-reference/payments/previous/v2023-08-01/payments/webhooks
Only the 2023-08-01 payload shape was checked; a merchant on another webhook version
may send fields this does not read.

SIGNATURE
`x-webhook-signature` is Base64(HMAC-SHA256(timestamp + raw body)), keyed with the
merchant's PG client secret (Cashfree has no separate webhook secret), where the
timestamp is the `x-webhook-timestamp` header (milliseconds since the epoch in Cashfree's
example). The two are joined with NO separator: the docs' pseudocode shows
`$timestamp.$payload`, but that dot is PHP's concatenation operator, and their PHP
(`$timestamp . $rawBody`) and Python (`timestamp+rawBody`) samples both join them
directly.

Cashfree documents no timestamp tolerance. The five minutes allowed here are OUR choice
(the same as signing.py), so a captured delivery cannot be replayed later; they are not
Cashfree's. Whether a retry (2, 10 and 30 minutes by default) is re-signed with a fresh
timestamp is not documented; if it is not, a late retry gets a 401 and the merchant
sees it in Cashfree's webhook log.

DELIVERY
At-least-once. `x-idempotency-header` is the documented dedupe key but exists only on
webhook versions from 2025-01-01. Without it the id is built from fields Cashfree always
sends (type, payment id, payment status), which is the same for every redelivery of one
event and different for the next status of the same payment.
Cashfree documents no ordering. Each webhook is classified on its own.

WHICH EVENTS
PAYMENT_FAILED_WEBHOOK and PAYMENT_USER_DROPPED_WEBHOOK are failures; the second is a
customer who walked away, which the PSP profile already keeps (config/psp/cashfree.yaml).
PAYMENT_SUCCESS_WEBHOOK stops the episode. PAYMENT_CHARGES_WEBHOOK (TDR charges, after a
success) and anything else are ignored.

CODES AND AMOUNTS
The failure is turned into the row a "Get Payments for an Order" export would give, and
goes through the same profile translation and the same row-to-event code as
`make import PSP=cashfree`, so a webhook and an import of one payment cannot disagree.
Amounts are rupees, possibly with decimals, read as Decimal and never as float.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from src.ingest.gateways import signing
from src.ingest.import_file import ImportError_, _parse_time, to_risk_event
from src.ingest.psp import is_failure, load_profile, translate
from src.ingest.webhook import MAX_KEY_LENGTH, IngestResult, Outcome
from src.market import get_market

SIGNATURE_HEADER = "x-webhook-signature"
TIMESTAMP_HEADER = "x-webhook-timestamp"
IDEMPOTENCY_HEADER = "x-idempotency-header"

FAILURES = frozenset({"PAYMENT_FAILED_WEBHOOK", "PAYMENT_USER_DROPPED_WEBHOOK"})
SUCCESS = "PAYMENT_SUCCESS_WEBHOOK"
# Milliseconds since the epoch is 13 digits until the year 2286; anything longer is not
# a timestamp, and int() of it is not worth the work.
MAX_TIMESTAMP_DIGITS = 16


class CashfreeGateway:
    name = "cashfree"

    def delivery_id(self, raw: bytes, headers: Mapping[str, str]) -> str | None:
        header = (headers.get(IDEMPOTENCY_HEADER) or "").strip()
        if header:
            return header
        try:
            doc = _parse(raw)
            payment = doc["data"]["payment"]
            parts = (str(doc["type"]), str(payment["cf_payment_id"]),
                     str(payment["payment_status"]))
        except (ValueError, KeyError, TypeError):
            return None
        return ":".join(parts)

    def verify(self, raw: bytes, headers: Mapping[str, str], secret: str,
               now: datetime) -> bool:
        if not isinstance(raw, bytes):
            raise TypeError("raw body must be bytes - never parse before verifying")
        given = headers.get(SIGNATURE_HEADER, "")
        stamp = headers.get(TIMESTAMP_HEADER, "")
        if (not given or not stamp.isascii() or not stamp.isdigit()
                or len(stamp) > MAX_TIMESTAMP_DIGITS):
            return False
        if abs(now.timestamp() - int(stamp) / 1000) > signing.TOLERANCE_SECONDS:
            return False
        digest = hmac.new(secret.encode("utf-8"), stamp.encode("ascii") + raw,
                          hashlib.sha256).digest()
        expected = base64.b64encode(digest).decode("ascii")
        return hmac.compare_digest(expected.encode(), given.encode("utf-8", "replace"))

    def normalise(self, raw: bytes, delivery_id: str | None) -> IngestResult:
        try:
            doc = _parse(raw)
            kind = str(doc["type"])
            if kind != SUCCESS and kind not in FAILURES:
                return IngestResult(Outcome.IGNORED, razorpay_event_id=delivery_id,
                                    note=f"unhandled webhook {kind}")
            data = doc["data"]
            order, payment = data["order"], data["payment"]
            if not isinstance(payment, dict) or not isinstance(order, dict):
                raise TypeError("data.order and data.payment must be objects")
            keys = _keys(order, payment)
        except (ValueError, KeyError, TypeError) as exc:
            return IngestResult(Outcome.MALFORMED, razorpay_event_id=delivery_id,
                                note=f"not a Cashfree payment webhook: {exc}")
        if kind == SUCCESS:
            return _success(doc, payment, keys, delivery_id)
        return _failure(doc, data, payment, keys, delivery_id)


def _parse(raw: bytes) -> dict[str, Any]:
    # parse_float=Decimal: 19.24 must reach the paise conversion as 19.24, not as the
    # nearest binary fraction.
    doc = json.loads(raw, parse_float=Decimal)
    if not isinstance(doc, dict):
        raise TypeError("body is not a JSON object")
    return doc


def _success(doc: dict[str, Any], payment: dict[str, Any], keys: tuple[str, ...],
             delivery_id: str | None) -> IngestResult:
    status = str(payment.get("payment_status") or "")
    if status != "SUCCESS" or not keys:
        return IngestResult(Outcome.MALFORMED, razorpay_event_id=delivery_id,
                            note=f"{SUCCESS} with payment_status {status or 'missing'} "
                                 "or no payment or order id; nothing to stop")
    return IngestResult(Outcome.STOP, stop_reason="payment_captured",
                        razorpay_event_id=delivery_id, correlation_keys=keys,
                        occurred_at=_paid_at(payment, doc),
                        note=f"money received via {SUCCESS}")


def _paid_at(payment: dict[str, Any], doc: dict[str, Any]) -> datetime | None:
    # When the money arrived, not when the attempt began: payment_time is the start of
    # the attempt (Get Payments for an Order, 2023-08-01), so it comes last.
    for found in (payment.get("payment_completion_time"), doc.get("event_time"),
                  payment.get("payment_time")):
        if found:
            try:
                return _parse_time(str(found))
            except ValueError:
                continue
    return None


def _keys(order: dict[str, Any], payment: dict[str, Any]) -> tuple[str, ...]:
    """The payment and the order: a failed attempt and the retry that later pays the
    order are different payments, and the order is what joins them."""
    found = [payment.get("cf_payment_id"), order.get("order_id")]
    return tuple(dict.fromkeys(
        str(k) for k in found if k is not None and 0 < len(str(k)) <= MAX_KEY_LENGTH))


def _failure(doc: dict[str, Any], data: dict[str, Any], payment: dict[str, Any],
             keys: tuple[str, ...], delivery_id: str | None) -> IngestResult:
    amount = payment.get("payment_amount")
    if isinstance(amount, bool) or not isinstance(amount, int | Decimal):
        return IngestResult(Outcome.MALFORMED, razorpay_event_id=delivery_id,
                            note=f"payment_amount {amount!r} is not a JSON number")
    currency = str(payment.get("payment_currency") or "").upper()
    market = get_market().currency.code
    if currency != market:
        return IngestResult(Outcome.IGNORED, razorpay_event_id=delivery_id,
                            note=f"currency {currency or 'missing'} is outside the verified "
                                 f"market ({market}); its contact rules are not checked")
    # The shape of one "Get Payments for an Order" object, which is what the profile is
    # written against. customer_id is null when the merchant did not send one; the
    # import then falls back to an anonymous id, and so does this.
    row = {**payment, "error_details": data.get("error_details"),
           "customer_id": (data.get("customer_details") or {}).get("customer_id")}
    if not row.get("payment_time") and doc.get("event_time"):
        row["payment_time"] = doc["event_time"]
    profile = load_profile("cashfree")
    if not is_failure(row, profile):
        return IngestResult(Outcome.IGNORED, razorpay_event_id=delivery_id,
                            note="payment status is not a failure")
    try:
        risk = to_risk_event(translate(row, profile), "merchant_demo", True)
    except (ImportError_, ValueError, TypeError) as exc:
        return IngestResult(Outcome.MALFORMED, razorpay_event_id=delivery_id,
                            note=f"could not normalise payload: {exc}")
    return IngestResult(Outcome.RISK_EVENT, risk_event=risk, razorpay_event_id=delivery_id,
                        correlation_keys=keys, occurred_at=risk.observed_at)
