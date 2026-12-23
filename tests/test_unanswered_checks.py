"""A check the gate cannot answer is never written down as an allowance.

Surfaces that take no customer facts (`recura check`, the MCP server) answer
"cannot_check" when a rule reads a fact nobody recorded. The contract check underneath
used to see only the facts it had, find nothing wrong, and record the question as
allowed, with a contact hold. The caller was told "cannot_check"; the record said
"allowed"; and the hold then blocked the next, identical question as a held slot.
"""

import json
from datetime import timedelta

from sqlalchemy import create_engine

from src.models import ActionType, Channel
from src.policy.check import (
    CANNOT_CHECK_RULE,
    PolicyCheckLog,
    customer_locks,
    verify_receipts,
)
from src.policy.records import ConsentRecord
from src.policy.unknowns import GateProposal, gate_check
from tests.test_cli import NOW


def _log_with_consent() -> PolicyCheckLog:
    log = PolicyCheckLog(create_engine("sqlite://", future=True))
    log.records.consent(ConsentRecord(customer_id="c1", channel="sms", status="given",
                                      at=NOW - timedelta(days=3)), NOW)
    return log


def _nudge(**extra) -> GateProposal:
    return GateProposal(event_id="e1", customer_id="c1", action=ActionType.NUDGE,
                        amount_paise=49900, episode_started_at=NOW - timedelta(days=1),
                        channel=Channel.SMS, template_id="tpl_funds_01", **extra)


def test_cannot_check_is_recorded_as_not_allowed_and_holds_no_slot():
    log = _log_with_consent()
    result = gate_check(_nudge(), NOW, log)
    assert result.answer == "cannot_check", result
    (row,) = log.for_customer("c1")
    assert not row["allowed"]
    assert CANNOT_CHECK_RULE in row["blocked_rules"]
    assert log.holds("c1", NOW) == []


def test_asking_again_gets_the_same_answer_not_a_held_slot():
    log = _log_with_consent()
    first = gate_check(_nudge(), NOW, log)
    second = gate_check(_nudge(), NOW + timedelta(minutes=1), log)
    assert first.answer == second.answer == "cannot_check", second
    assert not second.blocked_by


def test_cannot_check_offers_no_send_time():
    late = NOW.replace(hour=22)
    result = gate_check(_nudge(scheduled_at=late), late, _log_with_consent())
    assert result.answer == "cannot_check", result
    assert result.send_at is None


def test_a_refusal_resting_only_on_unrecorded_facts_is_recorded_as_cannot_check():
    log = _log_with_consent()
    retry = GateProposal(event_id="e1", customer_id="c1", action=ActionType.RETRY_NOW,
                         amount_paise=49900, episode_started_at=NOW - timedelta(days=1),
                         source_type="mandate", method="upi")   # no mandate_id: unknown
    result = gate_check(retry, NOW, log)
    assert result.answer == "cannot_check", result
    (row,) = log.for_customer("c1")
    assert json.loads(row["blocked_rules"]) == [CANNOT_CHECK_RULE]


def test_a_real_block_is_still_recorded_as_itself():
    log = _log_with_consent()
    late = NOW.replace(hour=22)
    retry = GateProposal(event_id="e1", customer_id="c1", action=ActionType.RETRY_NOW,
                         amount_paise=49900, episode_started_at=late - timedelta(days=40))
    result = gate_check(retry, late, log)
    assert result.answer == "blocked", result
    (row,) = log.for_customer("c1")
    recorded = json.loads(row["blocked_rules"])
    assert CANNOT_CHECK_RULE not in recorded
    assert {b.rule_id for b in result.blocked_by} <= set(recorded)


def test_lock_rows_are_not_mistaken_for_unreceipted_checks():
    # PostgreSQL and MySQL write a customer_locks row per customer, outside the record.
    log = _log_with_consent()
    gate_check(_nudge(), NOW, log)
    with log.engine.begin() as conn:
        conn.execute(customer_locks.insert().values(customer_id="c1"))
    assert verify_receipts(log).failures == []
