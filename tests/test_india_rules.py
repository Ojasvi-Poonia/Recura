"""The 2026 India rules: NPCI's UPI AutoPay limits, and what the benchmark does not see.

Each rule cites its primary source in policy.yaml's provenance block. These tests pin the
behaviour the plan (docs/plans/pilot-readiness.md) asks for, at the edges.
"""

from dataclasses import replace
from datetime import datetime, timedelta

from src.clock import IST
from src.models import ActionType
from src.policy.engine import evaluate, load_benchmark_policy, load_policy, rule_ids
from tests.test_policy import mk_decision, mk_state

OFF_PEAK = datetime(2026, 3, 10, 14, 0, tzinfo=IST)
NOTICED = OFF_PEAK - timedelta(hours=30)   # a pre-debit notice well over 24h old


def blocked(verdict) -> set[str]:
    return {b.rule_id for b in verdict.rules_blocked}


def upi_retry(action=ActionType.RETRY_NOW, **params):
    return mk_decision(action=action, source_type="mandate", **params)


# --- NPCI: non-peak execution ----------------------------------------------

def test_a_upi_autopay_retry_off_peak_is_allowed():
    verdict = evaluate(upi_retry(), mk_state(method="upi", pre_debit_notice_sent_at=NOTICED),
                       OFF_PEAK)
    assert verdict.allowed, verdict.rules_blocked


def test_an_immediate_upi_autopay_retry_in_either_peak_window_is_blocked():
    for hh, mm in ((10, 0), (12, 59), (17, 0), (21, 29)):
        at = OFF_PEAK.replace(hour=hh, minute=mm)
        verdict = evaluate(upi_retry(), mk_state(method="upi", pre_debit_notice_sent_at=NOTICED),
                           at)
        assert blocked(verdict) == {"retry.upi_autopay.peak_hours"}, (hh, mm)


def test_the_peak_window_ends_where_npci_says():
    for hh, mm in ((9, 59), (13, 0), (16, 59), (21, 30)):
        at = OFF_PEAK.replace(hour=hh, minute=mm)
        verdict = evaluate(upi_retry(), mk_state(method="upi", pre_debit_notice_sent_at=NOTICED),
                           at)
        assert "retry.upi_autopay.peak_hours" not in blocked(verdict), (hh, mm)


def test_a_scheduled_retry_in_a_peak_window_is_moved_to_its_end_not_refused():
    at = OFF_PEAK.replace(hour=18, minute=15)
    verdict = evaluate(upi_retry(ActionType.RETRY_SCHEDULED, scheduled_at=at),
                       mk_state(method="upi", pre_debit_notice_sent_at=NOTICED), OFF_PEAK)
    assert verdict.allowed
    assert verdict.modified_params["scheduled_at"] == at.replace(hour=21, minute=30)
    assert "retry.upi_autopay.peak_hours" in verdict.rules_modified


def test_the_peak_rule_reads_only_upi_mandates():
    at = OFF_PEAK.replace(hour=11)
    noticed = at - timedelta(hours=30)
    card = evaluate(upi_retry(), mk_state(method="card", pre_debit_notice_sent_at=noticed), at)
    payment = evaluate(mk_decision(action=ActionType.RETRY_NOW, source_type="payment"),
                       mk_state(method="upi"), at)
    unknown = evaluate(upi_retry(), mk_state(pre_debit_notice_sent_at=noticed), at)
    nudge = evaluate(mk_decision(source_type="mandate"), mk_state(method="upi"), at)
    for verdict in (card, payment, unknown, nudge):
        assert "retry.upi_autopay.peak_hours" not in blocked(verdict)
        assert "retry.upi_autopay.peak_hours" not in verdict.rules_modified


def test_a_peak_block_says_the_psp_holds_it_and_when_to_schedule():
    at = OFF_PEAK.replace(hour=11)
    verdict = evaluate(upi_retry(), mk_state(method="upi"), at)
    reason = next(b.reason for b in verdict.rules_blocked
                  if b.rule_id == "retry.upi_autopay.peak_hours")
    assert "PSP" in reason and "13:00" in reason


# --- NPCI: 1 attempt + 3 retries per sequence -------------------------------

def test_npci_attempt_cap_fires_when_the_contract_raises_its_own_cap():
    """The mandate-cycle cap (2) is stricter, so raise it to make NPCI's 4 the binding one."""
    policy = load_policy()
    raised = {**policy, "retry": {**policy["retry"], "max_attempts_per_mandate_cycle": 5}}
    state = mk_state(method="upi", pre_debit_notice_sent_at=NOTICED)

    three = evaluate(upi_retry(), replace(state, attempts_this_mandate_cycle=3), OFF_PEAK, raised)
    four = evaluate(upi_retry(), replace(state, attempts_this_mandate_cycle=4), OFF_PEAK, raised)
    assert three.allowed, three.rules_blocked
    assert blocked(four) == {"retry.upi_autopay.max_attempts_per_sequence"}


# --- the benchmark does not see any of this ----------------------------------

def test_the_new_rules_are_live_but_not_in_the_benchmark_contract():
    new = {"retry.upi_autopay.peak_hours", "retry.upi_autopay.max_attempts_per_sequence"}
    assert new <= set(rule_ids())
    assert not new & set(rule_ids(load_benchmark_policy()))
    at = OFF_PEAK.replace(hour=11)
    verdict = evaluate(upi_retry(), mk_state(method="upi", pre_debit_notice_sent_at=NOTICED),
                       at, load_benchmark_policy())
    assert verdict.allowed


def test_the_contract_check_applies_the_upi_rule_when_told_the_rail():
    from src.policy.check import ProposedAction, check

    proposal = ProposedAction(
        event_id="pay_1", customer_id="cust_1", action=ActionType.RETRY_NOW,
        amount_paise=49900, episode_started_at=OFF_PEAK - timedelta(days=1),
        source_type="mandate", method="upi",
        customer={"pre_debit_notice_sent_at": NOTICED})
    at_peak = check(proposal, OFF_PEAK.replace(hour=11))
    assert not at_peak.allowed
    assert [b.rule_id for b in at_peak.blocked_by] == ["retry.upi_autopay.peak_hours"]
    assert check(proposal, OFF_PEAK).allowed


# --- TRAI: 90 days before consent may be sought again ------------------------

def consent_request(**params):
    return mk_decision(purpose="consent_request", **params)


def test_consent_may_not_be_sought_again_at_day_89():
    at = OFF_PEAK
    verdict = evaluate(consent_request(),
                       mk_state(opted_out=True, opted_out_at=at - timedelta(days=89)), at)
    assert blocked(verdict) == {"contact.reconsent_after_opt_out_days"}


def test_consent_may_be_sought_again_at_day_90():
    at = OFF_PEAK
    verdict = evaluate(consent_request(),
                       mk_state(opted_out=True, opted_out_at=at - timedelta(days=90)), at)
    assert verdict.allowed, verdict.rules_blocked


def test_an_opt_out_at_an_unknown_time_cannot_be_checked_so_it_blocks():
    verdict = evaluate(consent_request(), mk_state(opted_out=True), OFF_PEAK)
    reasons = {b.rule_id: b.reason for b in verdict.rules_blocked}
    assert set(reasons) == {"contact.reconsent_after_opt_out_days"}
    assert reasons["contact.reconsent_after_opt_out_days"].startswith("Cannot check")


def test_an_ordinary_nudge_to_an_opted_out_customer_is_still_stopped():
    """The bar is about asking for consent; it never reopens recovery contact."""
    long_ago = OFF_PEAK - timedelta(days=400)
    verdict = evaluate(mk_decision(), mk_state(opted_out=True, opted_out_at=long_ago), OFF_PEAK)
    assert "episode.stop_on_opt_out" in blocked(verdict)


def test_a_consent_request_is_still_a_contact():
    """Weekly cap and contact window apply to it like any other message."""
    capped = evaluate(consent_request(), mk_state(contacts_last_7d=3), OFF_PEAK)
    assert "contact.max_per_customer_per_7d" in blocked(capped)
    late = OFF_PEAK.replace(hour=22)
    shifted = evaluate(consent_request(), mk_state(), late)
    assert "contact.quiet_hours" in shifted.rules_modified


def test_the_benchmark_contract_keeps_the_plain_opt_out_stop():
    at = OFF_PEAK
    verdict = evaluate(consent_request(),
                       mk_state(opted_out=True, opted_out_at=at - timedelta(days=200)),
                       at, load_benchmark_policy())
    assert blocked(verdict) == {"episode.stop_on_opt_out"}


def test_the_check_accepts_a_consent_request_only_as_a_nudge():
    import pytest
    from pydantic import ValidationError

    from src.policy.check import ProposedAction, check

    base = {"event_id": "pay_1", "customer_id": "cust_1", "amount_paise": 49900,
            "episode_started_at": OFF_PEAK - timedelta(days=1), "purpose": "consent_request"}
    with pytest.raises(ValidationError):
        ProposedAction(action=ActionType.RETRY_NOW, **base)
    proposal = ProposedAction(
        action=ActionType.NUDGE, channel="sms", template_id="tpl_consent_01", **base,
        customer={"opted_out": True, "opted_out_at": OFF_PEAK - timedelta(days=30)})
    result = check(proposal, OFF_PEAK)
    assert [b.rule_id for b in result.blocked_by] == ["contact.reconsent_after_opt_out_days"]
