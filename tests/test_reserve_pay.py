"""UPI Reserve Pay: a debit against a block must fit the block that is still there.

NPCI UPI Consolidated Circular v1.0 (18 September 2026), section 16. The remitter bank
keeps funds blocked "till the time mandate is expired, revoked or the mandate amount is
exhausted" (16.3), and every member checks the unutilised block before a debit (16.8).
The block is the proposal's own fact, so the rule checks it whenever it is given.
"""

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from src.clock import IST
from src.models import ActionType
from src.policy.check import ProposedAction, ReservePayBlock, verdict_for
from src.policy.engine import (
    ReservePay,
    evaluate,
    load_benchmark_policy,
    load_policy,
    rule_ids,
)
from tests.test_policy import mk_decision, mk_state

RULE = "retry.upi_reserve_pay.debit_within_block"
AT = datetime(2026, 3, 10, 14, 0, tzinfo=IST)   # outside the AutoPay peak windows


def block(remaining=50_000, expires=AT + timedelta(days=30), revoked=False) -> ReservePay:
    return ReservePay(remaining_paise=remaining, expires_at=expires, revoked=revoked)


def debit(action=ActionType.RETRY_NOW, amount=40_000, **params):
    return mk_decision(action=action, amount_paise=amount, source_type="mandate", **params)


def state(**kw):
    """A UPI debit with a pre-debit notice on record, so only the block is in question.
    Whether the RBI pre-debit rule reaches a Reserve Pay debit is not decided here: as a
    mandate debit, it is held to it."""
    return mk_state(method="upi", pre_debit_notice_sent_at=AT - timedelta(days=2), **kw)


def blocked(verdict) -> set[str]:
    return {b.rule_id for b in verdict.rules_blocked}


def test_a_debit_inside_the_block_is_allowed():
    verdict = evaluate(debit(), state(reserve_pay=block()), AT)
    assert verdict.allowed, verdict.rules_blocked


def test_a_debit_of_exactly_what_is_left_is_allowed():
    verdict = evaluate(debit(amount=50_000), state(reserve_pay=block()), AT)
    assert verdict.allowed, verdict.rules_blocked


def test_a_debit_larger_than_what_is_left_is_blocked():
    verdict = evaluate(debit(amount=50_001), state(reserve_pay=block()), AT)
    assert blocked(verdict) == {RULE}
    assert "500.00" in verdict.rules_blocked[0].reason


def test_a_debit_on_a_revoked_block_is_blocked():
    verdict = evaluate(debit(), state(reserve_pay=block(revoked=True)), AT)
    assert blocked(verdict) == {RULE}
    assert "revoked" in verdict.rules_blocked[0].reason


def test_a_debit_once_the_block_has_expired_is_blocked():
    verdict = evaluate(debit(), state(reserve_pay=block(expires=AT)), AT)
    assert blocked(verdict) == {RULE}
    assert "expired" in verdict.rules_blocked[0].reason


def test_a_scheduled_debit_is_judged_at_its_scheduled_time():
    expires = AT + timedelta(hours=2)
    later = debit(ActionType.RETRY_SCHEDULED, scheduled_at=(AT + timedelta(hours=3)).isoformat())
    sooner = debit(ActionType.RETRY_SCHEDULED, scheduled_at=(AT + timedelta(hours=1)).isoformat())
    held = state(reserve_pay=block(expires=expires))
    assert blocked(evaluate(later, held, AT)) == {RULE}
    assert evaluate(sooner, held, AT).allowed


def test_naming_a_block_never_takes_the_autopay_rules_away():
    """The block is the caller's word. Until a record says which mandates are Reserve
    Pay, naming one may add a refusal but must not remove the AutoPay limits."""
    peak = AT.replace(hour=11)
    assert "retry.upi_autopay.peak_hours" in blocked(
        evaluate(debit(), state(reserve_pay=block()), peak))
    raised = load_policy()
    raised = {**raised, "retry": {**raised["retry"], "max_attempts_per_mandate_cycle": 9}}
    four = state(reserve_pay=block(), attempts_this_mandate_cycle=4)
    assert "retry.upi_autopay.max_attempts_per_sequence" in blocked(
        evaluate(debit(), four, AT, raised))


def test_a_debit_scheduled_in_the_past_is_judged_now():
    expired = state(reserve_pay=block(expires=AT - timedelta(hours=1)))
    backdated = debit(ActionType.RETRY_SCHEDULED,
                      scheduled_at=(AT - timedelta(hours=2)).isoformat())
    assert blocked(evaluate(backdated, expired, AT)) == {RULE}


def test_an_exhausted_block_refuses_any_debit():
    verdict = evaluate(debit(amount=0), state(reserve_pay=block(remaining=0)), AT)
    assert blocked(verdict) == {RULE}


def test_times_with_no_zone_are_read_in_the_market_zone_by_the_engine():
    naive_expiry = state(reserve_pay=block(expires=datetime(2026, 3, 10, 13, 0)))
    assert blocked(evaluate(debit(), naive_expiry, AT)) == {RULE}
    later = debit(ActionType.RETRY_SCHEDULED, scheduled_at="2026-03-10T16:00:00")
    assert blocked(evaluate(later, state(reserve_pay=block(expires=AT + timedelta(hours=1))),
                            AT)) == {RULE}


def test_a_debit_with_no_block_is_not_judged_by_this_rule():
    verdict = evaluate(debit(amount=10**9), state(), AT.replace(hour=14))
    assert RULE not in blocked(verdict)


def test_the_rule_is_live_but_not_in_the_benchmark_contract():
    assert RULE in rule_ids()
    assert RULE not in rule_ids(load_benchmark_policy())


def _proposal(**kw) -> ProposedAction:
    base = {"event_id": "e1", "customer_id": "c1", "action": ActionType.RETRY_NOW,
            "amount_paise": 60_000, "episode_started_at": AT - timedelta(days=1),
            "method": "upi", "source_type": "mandate",
            "customer": {"pre_debit_notice_sent_at": AT - timedelta(days=2)},
            "reserve_pay": ReservePayBlock(remaining_paise=50_000,
                                           expires_at=AT + timedelta(days=30))}
    return ProposedAction(**{**base, **kw})


def test_the_contract_check_reads_the_block_from_the_proposal():
    verdict = verdict_for(_proposal(), AT.replace(hour=14))
    assert RULE in blocked(verdict)
    assert verdict_for(_proposal(amount_paise=50_000), AT.replace(hour=14)).allowed


@pytest.mark.parametrize("change", [
    {"action": ActionType.NUDGE},
    {"action": ActionType.SWITCH_METHOD},
    {"method": "card"},
    {"source_type": "payment"},
    {"amount_paise": 0},
])
def test_only_a_upi_mandate_debit_can_draw_on_a_block(change):
    with pytest.raises(ValidationError, match="reserve_pay"):
        _proposal(**change)


def test_the_block_reaches_the_check_through_the_records_path(tmp_path):
    from sqlalchemy import create_engine

    from src.policy.check import PolicyCheckLog, check
    log = PolicyCheckLog(create_engine(f"sqlite:///{tmp_path / 'c.db'}", future=True))
    over = check(_proposal(), AT, log)
    assert RULE in {b.rule_id for b in over.blocked_by}



def test_a_block_time_with_no_zone_is_read_in_the_market_zone():
    naive = _proposal(reserve_pay=ReservePayBlock(remaining_paise=50_000,
                                                 expires_at=datetime(2026, 3, 10, 15, 0)),
                      amount_paise=10_000)
    assert RULE in blocked(verdict_for(naive, AT.replace(hour=15, minute=30)))
    assert verdict_for(naive, AT).allowed


def test_a_debit_moved_out_of_a_peak_window_is_judged_where_it_will_run():
    """18:00 is in the 17:00-21:30 AutoPay window, so the debit runs at 21:30, after a
    block that expires at 20:00."""
    expires = AT.replace(hour=20)
    evening = debit(ActionType.RETRY_SCHEDULED, scheduled_at=AT.replace(hour=18).isoformat())
    verdict = evaluate(evening, state(reserve_pay=block(expires=expires)), AT)
    assert RULE in blocked(verdict)
