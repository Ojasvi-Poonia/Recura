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
AT = datetime(2026, 3, 10, 11, 0, tzinfo=IST)   # inside an AutoPay peak window, on purpose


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


def test_reserve_pay_debits_are_not_held_to_the_autopay_rules():
    """Section 12.8 is AutoPay. A Reserve Pay debit follows the user's purchase (16.7),
    so the AutoPay peak hours and its per-sequence cap do not apply to it."""
    four = state(reserve_pay=block(), attempts_this_mandate_cycle=4)
    raised = load_policy()
    raised = {**raised, "retry": {**raised["retry"], "max_attempts_per_mandate_cycle": 9}}
    verdict = evaluate(debit(), four, AT, raised)
    assert not blocked(verdict) & {"retry.upi_autopay.peak_hours",
                                   "retry.upi_autopay.max_attempts_per_sequence"}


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


def test_only_a_debit_can_draw_on_a_block():
    with pytest.raises(ValidationError, match="reserve_pay"):
        _proposal(action=ActionType.NUDGE)



def test_a_block_time_with_no_zone_is_read_in_the_market_zone():
    naive = _proposal(reserve_pay=ReservePayBlock(remaining_paise=50_000,
                                                 expires_at=datetime(2026, 3, 10, 13, 0)),
                      amount_paise=10_000)
    assert RULE in blocked(verdict_for(naive, AT.replace(hour=14)))
    assert verdict_for(naive, AT.replace(hour=12)).allowed
