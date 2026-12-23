"""Early release tests.

An allowed check holds the customer's slot for HOLD_FOR. A sender that is told yes and
then decides not to send used to keep the slot until it lapsed. It can now give it back,
by an insert into a table the database will not update or delete. These tests pin down
what a release frees, what it must never touch (a confirmed contact), and what it says
when there is nothing to release.
"""

import csv
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

import src.api.main as api
from src.clock import VirtualClock
from src.policy.check import (
    HOLD_FOR,
    SLOT_HELD_RULE,
    ContactRejected,
    HoldNotFound,
    HoldNotReleasable,
    PolicyCheckLog,
    check,
    export_contacts,
)
from tests.test_contact_holds import (
    NOW,
    consent_on_record,
    consent_via_api,
    contact,
    proposal,
    rules,
)

API_KEY = "key_release_test"
AUTH = {"Authorization": f"Bearer {API_KEY}"}


@pytest.fixture
def log(tmp_path):
    log = PolicyCheckLog(create_engine(f"sqlite:///{tmp_path / 'release.db'}", future=True))
    consent_on_record(log)
    return log


# -- ordering ----------------------------------------------------------------------


def _turn_is_held(log, customer_id) -> bool:
    lock = log._locks[zlib.crc32(customer_id.encode()) % len(log._locks)]
    if lock.acquire(blocking=False):
        lock.release()
        return False
    return True


def test_the_clock_is_read_only_once_the_customer_s_turn_is_held(log):
    """Read before the turn, an answer could be dated after a release it never saw."""
    first = check(proposal(), NOW, log)
    seen = []

    def clock():
        seen.append(_turn_is_held(log, "cust_1"))
        return NOW + timedelta(minutes=1)

    check(proposal(), clock, log)
    log.release(first.check_id, clock)
    log.confirm(contact(NOW), clock)

    assert seen == [True, True, True]


def test_concurrent_first_requests_share_one_check_log(tmp_path, monkeypatch):
    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'race.db'}")
    api._check_log_for.cache_clear()
    with ThreadPoolExecutor(max_workers=8) as pool:
        logs = list(pool.map(lambda _: api.check_log(), range(16)))
    api._check_log_for.cache_clear()

    assert len({id(log) for log in logs}) == 1


# -- giving the slot back -----------------------------------------------------------


def test_after_a_release_a_second_check_is_no_longer_refused_as_slot_held(log):
    first = check(proposal(), NOW, log)

    released = log.release(first.check_id, NOW + timedelta(minutes=2), "decided not to send")
    second = check(proposal(), NOW + timedelta(minutes=3), log)

    assert released.status == "released"
    assert SLOT_HELD_RULE not in rules(second)
    assert second.allowed
    assert second.history.held_contacts == 0


def test_the_hold_still_counts_until_the_moment_of_the_release(log):
    first = check(proposal(), NOW, log)
    log.release(first.check_id, NOW + timedelta(minutes=5))

    before = log.holds("cust_1", NOW + timedelta(minutes=4))
    after = log.holds("cust_1", NOW + timedelta(minutes=5))

    assert [h.check_id for h in before] == [first.check_id]
    assert after == []


def test_a_release_gives_back_the_weekly_count_and_the_last_contact_time(log):
    first = check(proposal(), NOW, log)
    log.release(first.check_id, NOW)

    second = check(proposal(), NOW + timedelta(minutes=1), log)

    assert second.history.contacts_last_7d == 0
    assert second.history.last_contact_at is None
    assert second.history.held_contacts == 0


def test_releasing_one_hold_leaves_another_customers_hold_alone(log):
    mine = check(proposal(), NOW, log)
    theirs = check(proposal(customer_id="cust_2"), NOW, log)

    log.release(mine.check_id, NOW)

    assert [h.check_id for h in log.holds("cust_2", NOW)] == [theirs.check_id]


def test_a_contact_cannot_be_confirmed_against_a_check_that_was_released(log):
    first = check(proposal(), NOW, log)
    log.release(first.check_id, NOW)

    with pytest.raises(ContactRejected, match="released"):
        log.confirm(contact(NOW, check_id=first.check_id), NOW)

    # Sent anyway, it is still a contact: recorded without the check, so flagged.
    assert not log.confirm(contact(NOW), NOW).checked


# -- what a release must not do -----------------------------------------------------


def test_releasing_a_confirmed_contact_is_refused_and_the_contact_still_counts(log):
    first = check(proposal(), NOW, log)
    log.confirm(contact(NOW, check_id=first.check_id), NOW)

    with pytest.raises(HoldNotReleasable, match="confirmed"):
        log.release(first.check_id, NOW + timedelta(minutes=1))

    after = check(proposal(), NOW + timedelta(minutes=2), log)
    assert after.history.recorded_contacts_last_7d == 1
    assert rules(after) == ["contact.min_hours_between"]


def test_releasing_a_refused_check_is_a_clear_error(log):
    refused = check(proposal(customer={"opted_out": True}), NOW, log)

    with pytest.raises(HoldNotReleasable, match="refused"):
        log.release(refused.check_id, NOW)


def test_releasing_a_check_that_held_no_slot_is_a_clear_error(log):
    retry = check(proposal(action="RETRY_NOW", channel=None, template_id=None), NOW, log)

    with pytest.raises(HoldNotReleasable, match="no contact slot"):
        log.release(retry.check_id, NOW)


def test_releasing_an_unknown_check_is_not_found(log):
    with pytest.raises(HoldNotFound):
        log.release("0" * 32, NOW)


def test_a_released_hold_is_not_a_contact_in_the_export(log, tmp_path):
    first = check(proposal(), NOW, log)
    log.release(first.check_id, NOW)
    sent = log.confirm(contact(NOW + timedelta(minutes=1)), NOW + timedelta(minutes=1))
    out = tmp_path / "contacts.csv"

    total, unchecked, breached = export_contacts(log, out)

    rows = list(csv.DictReader(out.open()))
    assert (total, unchecked, breached) == (1, 1, 0)
    assert [r["contact_id"] for r in rows] == [sent.contact_id]


# -- idempotence --------------------------------------------------------------------


def test_releasing_twice_says_it_was_already_released_and_keeps_the_first_time(log):
    first = check(proposal(), NOW, log)
    once = log.release(first.check_id, NOW + timedelta(minutes=1), "first")

    again = log.release(first.check_id, NOW + timedelta(minutes=2), "second")

    assert again.status == "already_released"
    assert again.at == once.at == NOW + timedelta(minutes=1)


def test_releasing_after_the_hold_lapsed_says_so_and_records_nothing(log):
    first = check(proposal(), NOW, log)

    late = log.release(first.check_id, NOW + HOLD_FOR + timedelta(seconds=1))

    assert late.status == "already_lapsed"
    assert late.at == NOW + HOLD_FOR
    with log.engine.begin() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM policy_hold_releases")).scalar() == 0


# -- the table ----------------------------------------------------------------------


@pytest.mark.parametrize("statement", [
    "UPDATE policy_hold_releases SET reason = 'edited'",
    "DELETE FROM policy_hold_releases",
])
def test_a_release_cannot_be_rewritten_or_undone_by_hand(log, statement):
    first = check(proposal(), NOW, log)
    log.release(first.check_id, NOW, "changed my mind")

    with pytest.raises(Exception, match="append-only"), log.engine.begin() as conn:
        conn.execute(text(statement))
    assert check(proposal(), NOW, log).allowed


# -- the API ------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'api.db'}")
    monkeypatch.setenv(api.API_KEY_ENV, API_KEY)
    monkeypatch.setattr(api.gate, "_clock", VirtualClock(NOW))
    api._recorder_for.cache_clear()
    api._check_log_for.cache_clear()
    client = TestClient(api.app)
    consent_via_api(client, AUTH)
    yield client
    api._recorder_for.cache_clear()
    api._check_log_for.cache_clear()


def ask(client, **kw) -> dict:
    return client.post("/policy/check", json=proposal(**kw).model_dump(mode="json"),
                       headers=AUTH).json()


def release(client, check_id, headers=AUTH, **body):
    return client.post(f"/policy/holds/{check_id}/release", json=body or None,
                       headers=headers)


def test_the_api_releases_a_hold_and_says_when(client):
    held = ask(client)

    reply = release(client, held["check_id"], reason="customer paid")

    assert reply.status_code == 200
    assert reply.json()["status"] == "released"
    assert reply.json()["check_id"] == held["check_id"]
    assert reply.json()["at"].startswith("2026-03-10T11:00")
    assert ask(client)["allowed"]


def test_the_api_release_is_idempotent(client):
    held = ask(client)
    release(client, held["check_id"])

    assert release(client, held["check_id"]).json()["status"] == "already_released"


def test_the_api_answers_not_found_and_conflict(client):
    refused = ask(client, customer={"opted_out": True})

    assert release(client, "0" * 32).status_code == 404
    assert release(client, refused["check_id"]).status_code == 409


def test_the_api_refuses_to_release_a_confirmed_contact(client):
    held = ask(client)
    client.post("/policy/contacts", headers=AUTH, json={
        "event_id": "pay_1", "customer_id": "cust_1", "channel": "sms",
        "contacted_at": NOW.isoformat(), "check_id": held["check_id"]})

    assert release(client, held["check_id"]).status_code == 409


def test_the_api_release_requires_the_key(client):
    held = ask(client)

    assert release(client, held["check_id"], headers={}).status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert release(client, held["check_id"], headers=wrong).status_code == 401
    assert not ask(client)["allowed"]        # still held: the unauthorised call did nothing


def test_the_api_limits_the_length_of_the_check_id(client):
    assert release(client, "x" * (api.MAX_ID_LENGTH + 1)).status_code == 422
