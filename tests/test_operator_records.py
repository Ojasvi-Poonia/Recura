"""Operator records: a caller's report can tighten what the record says, never loosen it.

Before these records, every fact about the customer except contact history came from
whoever asked the gate. Now consent, opt-out, debit attempts and pre-debit notices are
insert-only records the operator writes, and the gate counts its own allowances per day.
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, text

import src.api.main as api
from src.clock import IST, VirtualClock
from src.models import ActionType, Channel
from src.policy.check import CustomerState, PolicyCheckLog, ProposedAction, check, verdict_for
from src.policy.engine import load_policy
from src.policy.records import (
    ConsentRecord,
    DebitAttemptRecord,
    OptOutRecord,
    PreDebitNoticeRecord,
    RecordRejected,
)

NOW = datetime(2026, 3, 10, 14, 0, tzinfo=IST)     # Tuesday, off UPI peak, in contact hours
WHO = "cust_1"
API_KEY = "key_records_test"
AUTH = {"Authorization": f"Bearer {API_KEY}"}


@pytest.fixture
def log():
    return PolicyCheckLog(create_engine("sqlite://", future=True))


def nudge(**customer) -> ProposedAction:
    return ProposedAction(
        event_id="pay_1", customer_id=WHO, action="NUDGE", amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), failure_reason="insufficient_funds",
        channel="sms", template_id="tpl_funds_01",
        customer={"consented_channels": ["sms"], **customer})


def mandate_retry(**kw) -> ProposedAction:
    customer = kw.pop("customer", {})
    return ProposedAction(
        event_id="sub_1", customer_id=WHO, action="RETRY_NOW", amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), source_type="mandate",
        failure_reason="insufficient_funds", customer=customer, **kw)


def consent(log, status="given", at=NOW - timedelta(days=10), channel="sms"):
    log.records.consent(ConsentRecord(customer_id=WHO, channel=channel, status=status, at=at),
                        NOW)


def blocked(result) -> set[str]:
    return {b.rule_id for b in result.blocked_by}


# -- consent -----------------------------------------------------------------------

def test_a_customer_with_no_consent_row_has_no_consent_whatever_the_caller_says(log):
    result = check(nudge(), NOW, log)
    assert blocked(result) == {"contact.require_consent"}
    assert result.history.records.caller_looser_on == ("consented_channels",)


def test_consent_on_record_allows_and_a_later_withdrawal_takes_it_back(log):
    consent(log)
    assert check(nudge(), NOW, log).allowed
    consent(log, status="withdrawn", at=NOW - timedelta(days=1))
    assert "contact.require_consent" in blocked(check(nudge(), NOW, log))


def test_the_caller_can_still_narrow_consent(log):
    consent(log)
    assert blocked(check(nudge(consented_channels=[]), NOW, log)) == {"contact.require_consent"}


# -- opt-out -----------------------------------------------------------------------

def test_an_opt_out_on_record_stops_contact_even_if_the_caller_denies_it(log):
    consent(log, at=NOW - timedelta(days=20))
    log.records.opt_out(OptOutRecord(customer_id=WHO, at=NOW - timedelta(days=5)), NOW)
    result = check(nudge(opted_out=False), NOW, log)
    assert "episode.stop_on_opt_out" in blocked(result)
    assert "opted_out" in result.history.records.caller_looser_on


def test_a_consent_given_after_the_opt_out_lifts_it(log):
    log.records.opt_out(OptOutRecord(customer_id=WHO, at=NOW - timedelta(days=100)), NOW)
    consent(log, at=NOW - timedelta(days=5))
    assert check(nudge(), NOW, log).allowed


def test_the_recorded_opt_out_date_drives_the_90_day_bar(log):
    log.records.opt_out(OptOutRecord(customer_id=WHO, at=NOW - timedelta(days=40)), NOW)
    claim_old = nudge(opted_out=True, opted_out_at=(NOW - timedelta(days=400)).isoformat())
    asking = claim_old.model_copy(update={"purpose": "consent_request"})
    assert blocked(check(asking, NOW, log)) == {"contact.reconsent_after_opt_out_days"}


# -- debit attempts and pre-debit notices -------------------------------------------

def test_a_pre_debit_notice_counts_only_when_it_is_on_record(log):
    claimed = mandate_retry(mandate_id="mdt_1", sequence=3,
                            customer={"pre_debit_notice_sent_at": NOW - timedelta(hours=30)})
    assert "retry.pre_debit_notification_hours" in blocked(check(claimed, NOW, log))

    log.records.pre_debit_notice(PreDebitNoticeRecord(
        customer_id=WHO, mandate_id="mdt_1", sequence=3, at=NOW - timedelta(hours=30)), NOW)
    assert check(claimed, NOW, log).allowed

    no_mandate = mandate_retry(customer={"pre_debit_notice_sent_at": NOW - timedelta(hours=30)})
    assert "retry.pre_debit_notification_hours" in blocked(check(no_mandate, NOW, log))


def test_a_caller_claiming_a_later_notice_only_delays(log):
    log.records.pre_debit_notice(PreDebitNoticeRecord(
        customer_id=WHO, mandate_id="mdt_1", at=NOW - timedelta(hours=30)), NOW)
    later = mandate_retry(mandate_id="mdt_1",
                          customer={"pre_debit_notice_sent_at": NOW - timedelta(hours=2)})
    assert "retry.pre_debit_notification_hours" in blocked(check(later, NOW, log))


def test_recorded_attempts_on_the_sequence_count_against_the_cycle_cap(log):
    log.records.pre_debit_notice(PreDebitNoticeRecord(
        customer_id=WHO, mandate_id="mdt_1", sequence=3, at=NOW - timedelta(hours=30)), NOW)
    for i in range(2):
        log.records.debit_attempt(DebitAttemptRecord(
            customer_id=WHO, event_id=f"sub_{i}", mandate_id="mdt_1", sequence=3,
            at=NOW - timedelta(hours=3 - i)), NOW)
    result = check(mandate_retry(mandate_id="mdt_1", sequence=3), NOW, log)
    assert "retry.max_attempts_per_mandate_cycle" in blocked(result)
    other_sequence = check(mandate_retry(mandate_id="mdt_1", sequence=4,
                                         customer={}), NOW, log)
    assert "retry.max_attempts_per_mandate_cycle" not in blocked(other_sequence)


# -- the gate's own daily counts -------------------------------------------------------

def test_the_gate_counts_what_it_allowed_today(log):
    consent(log)
    policy = load_policy()
    tight = {**policy, "merchant": {**policy["merchant"], "daily_action_budget": 2}}
    for i in range(2):
        other = nudge().model_copy(update={"customer_id": f"cust_{i + 10}",
                                           "customer": CustomerState(consented_channels=())})
        other = other.model_copy(update={"action": ActionType.ESCALATE_HUMAN, "channel": None})
        assert check(other, NOW, log, tight).allowed
    result = check(nudge(merchant_actions_today=0), NOW, log, tight)
    assert "merchant.daily_action_budget" in blocked(result)
    assert result.history.records.gate_actions_today == 2
    assert result.history.records.gate_escalations_today == 2


# -- the record itself --------------------------------------------------------------

@pytest.mark.parametrize("table", ["consent_records", "opt_out_records", "debit_attempts",
                                   "pre_debit_notices"])
@pytest.mark.parametrize("statement", ["UPDATE {t} SET customer_id = 'x'", "DELETE FROM {t}"])
def test_a_record_cannot_be_edited_or_deleted(log, table, statement):
    consent(log)
    log.records.opt_out(OptOutRecord(customer_id=WHO, at=NOW), NOW)
    log.records.debit_attempt(DebitAttemptRecord(customer_id=WHO, event_id="e", at=NOW), NOW)
    log.records.pre_debit_notice(PreDebitNoticeRecord(customer_id=WHO, mandate_id="m", at=NOW),
                                 NOW)
    with pytest.raises(Exception), log.engine.begin() as conn:  # noqa: B017 - any refusal
        conn.execute(text(statement.format(t=table)))


def test_a_record_dated_in_the_future_is_refused(log):
    with pytest.raises(RecordRejected):
        consent(log, at=NOW + timedelta(hours=1))


def test_a_ref_sent_twice_is_recorded_once(log):
    rec = OptOutRecord(customer_id=WHO, at=NOW, ref="crm_42")
    first, second = log.records.opt_out(rec, NOW), log.records.opt_out(rec, NOW)
    assert second.already_recorded and second.record_id == first.record_id
    with pytest.raises(RecordRejected):
        log.records.opt_out(rec.model_copy(update={"customer_id": "cust_2"}), NOW)


# -- no caller can loosen a covered field -------------------------------------------

@settings(max_examples=60, deadline=None)
@given(consented=st.lists(st.sampled_from(list(Channel)), unique=True),
       opted_out=st.booleans(),
       attempts=st.integers(0, 5),
       notice_hours=st.one_of(st.none(), st.integers(0, 72)),
       actions_today=st.integers(0, 3),
       action=st.sampled_from(["NUDGE", "RETRY_NOW", "ESCALATE_HUMAN"]))
def test_a_caller_report_never_makes_the_answer_looser_than_the_record(
        consented, opted_out, attempts, notice_hours, actions_today, action):
    log = PolicyCheckLog(create_engine("sqlite://", future=True))
    log.records.consent(ConsentRecord(customer_id=WHO, channel="email", status="given",
                                      at=NOW - timedelta(days=9)), NOW)
    log.records.debit_attempt(DebitAttemptRecord(customer_id=WHO, event_id="pay_1",
                                                 at=NOW - timedelta(hours=5)), NOW)
    log.records.pre_debit_notice(PreDebitNoticeRecord(customer_id=WHO, mandate_id="mdt_1",
                                                      at=NOW - timedelta(hours=10)), NOW)
    caller = CustomerState(
        consented_channels=tuple(consented), opted_out=opted_out, attempts_made=attempts,
        attempts_this_mandate_cycle=attempts,
        pre_debit_notice_sent_at=(None if notice_hours is None
                                  else NOW - timedelta(hours=notice_hours)),
        merchant_actions_today=actions_today)
    proposal = ProposedAction(
        event_id="pay_1", customer_id=WHO, action=action, amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), source_type="mandate", mandate_id="mdt_1",
        sequence=1, failure_reason="insufficient_funds",
        channel="email" if action == "NUDGE" else None, customer=caller)
    with_records = check(proposal, NOW, log)

    # The same question answered from the record alone, with no caller claims at all.
    used = with_records.history.records
    record_only = proposal.model_copy(update={"customer": CustomerState(
        consented_channels=used.consented_channels, opted_out=used.opted_out,
        attempts_made=used.attempts_made,
        attempts_this_mandate_cycle=used.attempts_this_mandate_cycle or 0,
        pre_debit_notice_sent_at=used.pre_debit_notice_sent_at,
        merchant_actions_today=used.gate_actions_today)})
    if with_records.allowed:
        assert verdict_for(record_only, NOW).allowed


# -- the API ------------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'records.db'}")
    monkeypatch.setenv(api.API_KEY_ENV, API_KEY)
    monkeypatch.setattr(api.gate, "_clock", VirtualClock(NOW))
    api._recorder_for.cache_clear()
    api._check_log_for.cache_clear()
    yield TestClient(api.app)
    api._recorder_for.cache_clear()
    api._check_log_for.cache_clear()


def test_records_need_the_api_key_and_refuse_the_future(client):
    body = {"customer_id": WHO, "channel": "sms", "status": "given",
            "at": (NOW - timedelta(days=1)).isoformat()}
    assert client.post("/records/consent", json=body).status_code == 401
    assert client.post("/records/consent", json=body, headers=AUTH).status_code == 200
    future = {**body, "at": (NOW + timedelta(days=1)).isoformat()}
    assert client.post("/records/consent", json=future, headers=AUTH).status_code == 409
    for path, payload in (
            ("/records/opt-out", {"customer_id": WHO, "at": NOW.isoformat()}),
            ("/records/debit-attempts", {"customer_id": WHO, "event_id": "e",
                                         "at": NOW.isoformat()}),
            ("/records/pre-debit-notices", {"customer_id": WHO, "mandate_id": "m",
                                            "at": NOW.isoformat()})):
        assert client.post(path, json=payload, headers=AUTH).status_code == 200, path


def test_a_recorded_consent_reaches_the_check(client):
    ask = nudge().model_dump(mode="json")
    first = client.post("/policy/check", json=ask, headers=AUTH).json()
    assert not first["allowed"]
    client.post("/records/consent", headers=AUTH, json={
        "customer_id": WHO, "channel": "sms", "status": "given",
        "at": (NOW - timedelta(days=1)).isoformat()})
    assert client.post("/policy/check", json=ask, headers=AUTH).json()["allowed"]


def test_an_undated_opt_out_from_the_caller_is_not_dated_by_an_older_record(log):
    log.records.opt_out(OptOutRecord(customer_id=WHO, at=NOW - timedelta(days=100)), NOW)
    undated = nudge(opted_out=True).model_copy(update={"purpose": "consent_request"})
    assert "contact.reconsent_after_opt_out_days" in blocked(check(undated, NOW, log))
