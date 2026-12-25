"""Episode records: payment, dispute, late authorisation and promise to pay.

These four facts used to come only from whoever asked the gate, so an agent that wanted
a yes could say the customer had not paid. Now the operator records them. A record can
only prove a fact true, so it can only add a refusal: with no record the fact is still
unknown, and a surface that takes no caller facts still answers "cannot check".
"""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from src.models import ActionType, Channel
from src.policy.check import PolicyCheckLog, check, verify_receipts
from src.policy.engine import load_policy
from src.policy.records import ConsentRecord, EpisodeEventRecord, RecordRejected
from src.policy.unknowns import GateProposal, gate_check
from tests.test_operator_records import AUTH, NOW, WHO, client, nudge  # noqa: F401

STOPS = {
    "paid": "episode.stop_on_payment",
    "disputed": "episode.stop_on_dispute",
    "late_authorised": "episode.stop_on_late_authorisation",
}


@pytest.fixture
def log():
    log = PolicyCheckLog(create_engine("sqlite://", future=True))
    log.records.consent(ConsentRecord(customer_id=WHO, channel="sms", status="given",
                                      at=NOW - timedelta(days=10)), NOW)
    return log


def event(log, kind, *, event_id="pay_1", at=NOW - timedelta(hours=1), due_at=None):
    return log.records.episode_event(
        EpisodeEventRecord(customer_id=WHO, event_id=event_id, kind=kind, at=at,
                           due_at=due_at), NOW)


def blocked(result):
    return {b.rule_id for b in result.blocked_by}


def gate(log, **extra):
    return gate_check(GateProposal(
        event_id="pay_1", customer_id=WHO, action=ActionType.NUDGE, amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), channel=Channel.SMS,
        template_id="tpl_funds_01", **extra), NOW, log)


# -- the contract check, with the caller's report --------------------------------------

@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_recorded_stop_refuses_whatever_the_caller_says(log, kind):
    event(log, kind)
    result = check(nudge(**{kind: False}), NOW, log)
    assert STOPS[kind] in blocked(result)
    used = result.history.records
    assert getattr(used, kind) is True and kind in used.caller_looser_on


def test_a_record_for_another_episode_does_not_apply(log):
    event(log, "paid", event_id="pay_2")
    result = check(nudge(), NOW, log)
    assert result.allowed and result.history.records.paid is False


def test_the_caller_can_still_say_more_than_the_record(log):
    assert "episode.stop_on_payment" in blocked(check(nudge(paid=True), NOW, log))


def test_a_promise_breaks_only_once_its_window_closes_unpaid(log):
    event(log, "promise_to_pay", at=NOW - timedelta(days=2), due_at=NOW + timedelta(hours=3))
    assert check(nudge(), NOW, log).history.records.broken_promise_to_pay is False
    later = NOW + timedelta(hours=4)
    result = check(nudge(), later, log)
    assert "escalation.after_broken_promise_to_pay" in blocked(result)
    assert result.history.records.broken_promise_to_pay is True


def test_a_promise_kept_is_not_broken(log):
    event(log, "promise_to_pay", at=NOW - timedelta(days=2), due_at=NOW - timedelta(hours=3))
    event(log, "paid", at=NOW - timedelta(hours=4))
    used = check(nudge(), NOW, log).history.records
    assert used.paid and not used.broken_promise_to_pay


def test_an_event_after_the_time_asked_is_not_yet_true(log):
    event(log, "paid", at=NOW - timedelta(hours=1))
    assert check(nudge(), NOW - timedelta(hours=2), log).allowed


# -- surfaces that take no caller facts -----------------------------------------------

@pytest.mark.parametrize("kind", sorted(STOPS))
def test_the_gate_reports_a_recorded_stop_as_a_block(log, kind):
    event(log, kind)
    result = gate(log)
    assert result.answer == "blocked" and STOPS[kind] in {b.rule_id for b in result.blocked_by}
    assert STOPS[kind] not in {u.rule_id for u in result.unchecked}


def test_with_no_record_the_fact_stays_unknown_and_never_allows(log):
    result = gate(log)
    assert result.answer == "cannot_check" and not result.allowed
    assert set(STOPS.values()) <= {u.rule_id for u in result.unchecked}


def test_the_gate_reports_a_broken_promise_as_a_block(log):
    event(log, "promise_to_pay", at=NOW - timedelta(days=2), due_at=NOW - timedelta(hours=1))
    result = gate(log)
    assert "escalation.after_broken_promise_to_pay" in {b.rule_id for b in result.blocked_by}


# -- the record itself ------------------------------------------------------------------

def test_a_promise_needs_a_due_time_and_nothing_else_takes_one():
    with pytest.raises(ValidationError, match="due_at"):
        EpisodeEventRecord(customer_id=WHO, event_id="e", kind="promise_to_pay", at=NOW)
    with pytest.raises(ValidationError, match="due_at"):
        EpisodeEventRecord(customer_id=WHO, event_id="e", kind="paid", at=NOW, due_at=NOW)
    with pytest.raises(ValidationError, match="due_at"):
        EpisodeEventRecord(customer_id=WHO, event_id="e", kind="promise_to_pay", at=NOW,
                           due_at=NOW - timedelta(minutes=1))


def test_a_future_event_is_refused(log):
    with pytest.raises(RecordRejected):
        event(log, "paid", at=NOW + timedelta(days=1))


@pytest.mark.parametrize("statement", ["UPDATE episode_events SET kind = 'paid'",
                                       "DELETE FROM episode_events"])
def test_an_episode_record_cannot_be_edited_or_deleted(log, statement):
    event(log, "disputed")
    with pytest.raises(Exception), log.engine.begin() as conn:  # noqa: B017 - any refusal
        conn.execute(text(statement))


def test_episode_records_are_receipted(log):
    event(log, "paid")
    assert verify_receipts(log).ok


def test_the_api_records_an_episode_event(client):  # noqa: F811
    body = {"customer_id": WHO, "event_id": "pay_1", "kind": "disputed",
            "at": (NOW - timedelta(hours=1)).isoformat(), "ref": "dsp_1"}
    assert client.post("/records/episode-events", json=body).status_code == 401
    first = client.post("/records/episode-events", json=body, headers=AUTH)
    again = client.post("/records/episode-events", json=body, headers=AUTH)
    assert first.status_code == 200 and again.json()["already_recorded"] is True


# -- review findings ---------------------------------------------------------------------

def test_a_ref_sent_again_with_a_different_fact_is_refused(log):
    log.records.episode_event(EpisodeEventRecord(
        customer_id=WHO, event_id="pay_1", kind="promise_to_pay", at=NOW - timedelta(hours=2),
        due_at=NOW + timedelta(days=1), ref="r1"), NOW)
    with pytest.raises(RecordRejected, match="different record"):
        log.records.episode_event(EpisodeEventRecord(
            customer_id=WHO, event_id="pay_1", kind="paid", at=NOW - timedelta(hours=1),
            ref="r1"), NOW)
    same = log.records.episode_event(EpisodeEventRecord(
        customer_id=WHO, event_id="pay_1", kind="promise_to_pay",
        at=(NOW - timedelta(hours=2)).astimezone(UTC), due_at=NOW + timedelta(days=1),
        ref="r1"), NOW)
    assert same.already_recorded


def test_customer_ids_match_exactly(log):
    log.records.episode_event(EpisodeEventRecord(
        customer_id=WHO.upper(), event_id="pay_1", kind="paid", at=NOW - timedelta(hours=1)),
        NOW)
    assert log.records.episode_facts(WHO, "pay_1", NOW).paid is False


def test_a_proven_fact_never_stands_in_for_a_rule_that_is_off(log):
    policy = load_policy()
    off = {**policy, "episode": {**policy["episode"], "stop_on_payment": False}}
    event(log, "paid")
    result = gate_check(GateProposal(
        event_id="pay_1", customer_id=WHO, action=ActionType.NUDGE, amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), channel=Channel.SMS,
        template_id="tpl_funds_01"), NOW, log, off)
    assert not result.allowed
    assert "episode.stop_on_payment" in {u.rule_id for u in result.unchecked}


def test_a_late_payment_does_not_unbreak_a_promise(log):
    event(log, "promise_to_pay", at=NOW - timedelta(days=2), due_at=NOW - timedelta(hours=3))
    event(log, "paid", at=NOW - timedelta(hours=1))
    facts = log.records.episode_facts(WHO, "pay_1", NOW)
    assert facts.paid and facts.broken_promise_to_pay


def test_a_newer_promise_does_not_unbreak_a_broken_one(log):
    event(log, "promise_to_pay", at=NOW - timedelta(days=3), due_at=NOW - timedelta(days=2))
    event(log, "promise_to_pay", at=NOW - timedelta(days=1), due_at=NOW + timedelta(days=1))
    assert log.records.episode_facts(WHO, "pay_1", NOW).broken_promise_to_pay is True


def test_event_ids_that_look_like_times_compare_literally(log):
    log.records.episode_event(EpisodeEventRecord(
        customer_id=WHO, event_id="2026-12-20T10:00:00+05:30", kind="disputed",
        at=NOW - timedelta(hours=1), ref="r_t"), NOW)
    with pytest.raises(RecordRejected, match="different record"):
        log.records.episode_event(EpisodeEventRecord(
            customer_id=WHO, event_id="2026-12-20T04:30:00+00:00", kind="disputed",
            at=NOW - timedelta(hours=1), ref="r_t"), NOW)


def test_a_promise_is_not_broken_at_its_due_time_only_after_it(log):
    event(log, "promise_to_pay", at=NOW - timedelta(days=1), due_at=NOW)
    assert log.records.episode_facts(WHO, "pay_1", NOW).broken_promise_to_pay is False
    later = NOW + timedelta(seconds=1)
    assert log.records.episode_facts(WHO, "pay_1", later).broken_promise_to_pay is True


def test_an_event_inside_the_skew_window_is_not_yet_true(log):
    event(log, "paid", at=NOW + timedelta(minutes=4))     # accepted: within clock skew
    assert log.records.episode_facts(WHO, "pay_1", NOW).paid is False


def test_a_far_future_due_time_does_not_break_the_check(log):
    event(log, "promise_to_pay", at=NOW - timedelta(hours=1),
          due_at=datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC))
    assert check(nudge(), NOW, log).allowed
