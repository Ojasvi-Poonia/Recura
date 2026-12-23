"""Cashfree's own webhooks: its signature, its payload, one decision core.

The samples under tests/data/cashfree/ are Cashfree's published 2023-08-01 payloads,
verbatim except for synthetic contact details (see the README beside them). Nothing here was verified against a live
Cashfree account; only the payload shape in their docs.
"""

import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.api.main as api
from src.clock import IST, VirtualClock
from src.ingest.gateways import gateways, get_gateway, secret_env
from src.ingest.import_file import ImportError_, to_risk_event
from src.ingest.psp import load_profile, translate
from src.ingest.webhook import Outcome

DATA = Path(__file__).parent / "data" / "cashfree"
SECRET = "cf_client_secret_test"
NOW = datetime(2025, 4, 3, 15, 0, tzinfo=IST)
cashfree = get_gateway("cashfree")


def sample(name: str) -> bytes:
    return (DATA / f"{name}.json").read_bytes()


def edited(name: str, **changes) -> bytes:
    """A sample with `a.b.c` paths replaced. Re-serialised, so it is a different body."""
    doc = json.loads(sample(name))
    for path, value in changes.items():
        *parents, leaf = path.split(".")
        node = doc
        for part in parents:
            node = node[part]
        node[leaf] = value
    return json.dumps(doc).encode()


def sign_cf(raw: bytes, secret: str = SECRET, timestamp: str | None = None) -> dict:
    """Cashfree's scheme: Base64(HMAC-SHA256(timestamp + raw body)), no separator."""
    ts = timestamp or str(int(NOW.timestamp() * 1000))
    digest = hmac.new(secret.encode(), ts.encode() + raw, hashlib.sha256).digest()
    return {"x-webhook-signature": base64.b64encode(digest).decode(),
            "x-webhook-timestamp": ts}


# -- signature ----------------------------------------------------------------------


def test_a_correctly_signed_sample_verifies():
    raw = sample("failed")

    assert cashfree.verify(raw, sign_cf(raw), SECRET, NOW)


def test_one_changed_byte_in_the_body_fails():
    raw = sample("failed")
    headers = sign_cf(raw)

    assert not cashfree.verify(raw.replace(b"1924", b"1925", 1), headers, SECRET, NOW)


def test_the_wrong_secret_fails():
    raw = sample("failed")

    assert not cashfree.verify(raw, sign_cf(raw, "someone_elses"), SECRET, NOW)


@pytest.mark.parametrize("drop", ["x-webhook-signature", "x-webhook-timestamp"])
def test_a_missing_header_fails(drop):
    raw = sample("failed")
    headers = {k: v for k, v in sign_cf(raw).items() if k != drop}

    assert not cashfree.verify(raw, headers, SECRET, NOW)


def test_a_timestamp_that_is_not_a_number_fails():
    raw = sample("failed")

    assert not cashfree.verify(raw, sign_cf(raw, timestamp="yesterday"), SECRET, NOW)


@pytest.mark.parametrize("stamp", ["١٧٤٣٦٧٢٦٠٠٠٠٠", "9" * 40])
def test_a_timestamp_that_is_not_ascii_or_absurdly_long_fails_without_raising(stamp):
    raw = sample("failed")
    headers = {**sign_cf(raw), "x-webhook-timestamp": stamp}

    assert cashfree.verify(raw, headers, SECRET, NOW) is False


def test_a_stale_timestamp_fails_even_when_the_signature_is_right():
    raw = sample("failed")
    headers = sign_cf(raw)

    assert cashfree.verify(raw, headers, SECRET, NOW + timedelta(minutes=4))
    assert not cashfree.verify(raw, headers, SECRET, NOW + timedelta(minutes=6))


# -- payloads -----------------------------------------------------------------------


def test_the_failed_sample_is_a_failure_of_192400_paise_by_cardless_emi():
    result = cashfree.normalise(sample("failed"), "cashfree:x")

    risk = result.risk_event
    assert result.outcome is Outcome.RISK_EVENT
    assert risk.amount_paise == 192400 and risk.currency == "INR"
    assert risk.method == "cardless_emi"
    assert risk.event_id == "5114917126974"
    assert risk.customer_id == "anon_5114917126974"      # customer_id is null
    assert risk.observed_at == datetime(2025, 4, 3, 14, 57, 38, tzinfo=IST)
    assert set(result.correlation_keys) == {"5114917126974",
                                            "CFPay_d8bjgga36hmg_gc2pgapl4t"}


@pytest.mark.parametrize("subcode, code, reason", [
    ("Z9", "U30", "insufficient_funds"),    # subcode first, as in the profile
    (None, "XL", "card_expired"),
    (None, "NOT_A_CODE", "NOT_A_CODE"),     # unlisted: passes through, handled as UNKNOWN
])
def test_a_webhook_reason_is_what_the_profile_import_gives_for_the_same_object(
        subcode, code, reason):
    raw = edited("failed", **{"data.error_details.error_subcode_raw": subcode,
                              "data.error_details.error_code_raw": code})
    payment = json.loads(raw)["data"]
    row = {**payment["payment"], "error_details": payment["error_details"]}
    imported = to_risk_event(translate(row, load_profile("cashfree")), "m", True)

    risk = cashfree.normalise(raw, None).risk_event

    assert risk.razorpay_error.reason == reason
    assert risk.razorpay_error == imported.razorpay_error
    assert risk.amount_paise == imported.amount_paise


def test_a_user_dropped_payment_is_a_failure_with_its_customer():
    result = cashfree.normalise(sample("user_dropped"), None)

    assert result.outcome is Outcome.RISK_EVENT
    assert result.risk_event.customer_id == "7112AAA812234"
    assert result.risk_event.method == "net_banking"
    assert result.risk_event.amount_paise == 200


@pytest.mark.parametrize("rupees, paise", [("1.5", 150), ("19.24", 1924), ("0.07", 7)])
def test_a_fractional_rupee_amount_converts_exactly(rupees, paise):
    raw = sample("failed").replace(b'"payment_amount": 1924', b'"payment_amount": '
                                   + rupees.encode())

    assert cashfree.normalise(raw, None).risk_event.amount_paise == paise
    assert Decimal(rupees) * 100 == paise


@pytest.mark.parametrize("amount", [b"1.005", b'"1924"', b"Infinity", b"-5", b"true"])
def test_an_amount_that_is_not_whole_paise_or_not_a_number_is_malformed(amount):
    raw = sample("failed").replace(b'"payment_amount": 1924', b'"payment_amount": ' + amount)

    assert cashfree.normalise(raw, None).outcome is Outcome.MALFORMED


@pytest.mark.parametrize("amount", ["1.005", "Infinity", "NaN", "-1"])
def test_an_import_refuses_an_amount_it_would_otherwise_have_to_round_or_guess(amount):
    row = {"event_id": "pay_1", "amount": amount, "failed_at": "2026-03-10T10:00:00+05:30"}

    with pytest.raises(ImportError_, match="whole number|unreadable"):
        to_risk_event(row, "merchant_demo", True)


def test_a_payment_in_another_currency_is_ignored_not_decided_on():
    raw = edited("failed", **{"data.payment.payment_currency": "USD"})

    assert cashfree.normalise(raw, None).outcome is Outcome.IGNORED


def test_a_success_is_a_stop_on_its_payment_and_its_order():
    result = cashfree.normalise(sample("success"), None)

    assert result.outcome is Outcome.STOP and result.stop_reason == "payment_captured"
    assert set(result.correlation_keys) == {"1453002795", "order_OFR_2"}


def test_a_success_is_dated_when_the_money_arrived_not_when_the_attempt_began():
    raw = edited("success", event_time="2025-04-03T15:30:00+05:30",
                 **{"data.payment.payment_time": "2025-04-03T15:00:00+05:30"})

    assert cashfree.normalise(raw, None).occurred_at == datetime(2025, 4, 3, 15, 30,
                                                                 tzinfo=IST)


@pytest.mark.parametrize("changes", [
    {"data.payment.payment_status": "FAILED"},
    {"data.payment.cf_payment_id": None, "data.order.order_id": None},
])
def test_a_success_that_is_not_one_or_names_nothing_stops_nothing(changes):
    result = cashfree.normalise(edited("success", **changes), None)

    assert result.outcome is Outcome.MALFORMED


def test_the_charges_webhook_and_unknown_types_are_ignored():
    raw = edited("success", type="PAYMENT_CHARGES_WEBHOOK")

    assert cashfree.normalise(raw, None).outcome is Outcome.IGNORED
    assert cashfree.normalise(b'{"type": "X"}', None).outcome is Outcome.IGNORED


def test_a_body_that_is_not_a_cashfree_webhook_is_malformed():
    assert cashfree.normalise(b"[1]", None).outcome is Outcome.MALFORMED
    assert cashfree.normalise(b"not json", None).outcome is Outcome.MALFORMED


def test_the_delivery_id_is_cashfrees_header_when_it_sends_one():
    raw = sample("failed")

    assert cashfree.delivery_id(raw, {"x-idempotency-header": "abc123"}) == "abc123"


def test_without_the_header_the_delivery_id_is_stable_and_names_the_payment():
    raw = sample("failed")

    first = cashfree.delivery_id(raw, {})
    again = cashfree.delivery_id(raw + b"\n", {})        # a retry is the same webhook

    assert first == again and "5114917126974" in first and "FAILED" in first
    assert first != cashfree.delivery_id(sample("user_dropped"), {})
    assert cashfree.delivery_id(b"nope", {}) is None


# -- the receiver -------------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'cf.db'}")
    monkeypatch.setenv(api.API_KEY_ENV, "key_cf")
    for name in gateways():
        monkeypatch.setenv(secret_env(name), SECRET)
    monkeypatch.setattr(api.gate, "_clock", VirtualClock(NOW))
    api._recorder_for.cache_clear()
    api._check_log_for.cache_clear()
    yield TestClient(api.app)
    api._recorder_for.cache_clear()
    api._check_log_for.cache_clear()


def post(client, raw, **extra):
    return client.post("/webhooks/cashfree", content=raw,
                       headers={**sign_cf(raw), **extra})


def test_a_user_dropped_payment_then_its_success_on_the_order_ends_the_episode(client):
    dropped = edited("user_dropped", **{"data.payment.payment_time":
                                        "2025-04-03T14:50:00+05:30"})
    paid = edited("success", event_time="2025-04-03T14:56:00+05:30",
                  **{"data.order.order_id": "order_02",
                     "data.payment.cf_payment_id": "975672266",
                     "data.payment.payment_time": "2025-04-03T14:55:00+05:30"})

    first = post(client, dropped)
    second = post(client, paid)
    summary = client.get("/shadow/summary", headers={"Authorization": "Bearer key_cf"}).json()

    assert first.json()["shadow"]["executed"] is False
    assert second.json()["outcome"] == "stop"
    assert summary["paid_unaided"] == 1


def test_a_redelivered_webhook_is_a_duplicate(client):
    raw = sample("failed")

    assert post(client, raw).json()["outcome"] == "risk_event"
    assert post(client, raw).json()["outcome"] == "duplicate"


def test_the_same_idempotency_header_is_a_duplicate_even_if_the_body_differs(client):
    post(client, sample("failed"), **{"x-idempotency-header": "h1"})

    again = post(client, edited("failed", **{"data.payment.payment_message": "x"}),
                 **{"x-idempotency-header": "h1"})

    assert again.json()["outcome"] == "duplicate"


def test_a_cashfree_body_signed_with_the_wrong_secret_is_refused(client):
    raw = sample("failed")
    r = client.post("/webhooks/cashfree", content=raw, headers=sign_cf(raw, "wrong"))

    assert r.status_code == 401


def test_an_unconfigured_cashfree_secret_fails_closed(client, monkeypatch):
    monkeypatch.delenv(secret_env("cashfree"))

    r = post(client, sample("failed"))

    assert r.status_code == 503 and secret_env("cashfree") in r.json()["detail"]
