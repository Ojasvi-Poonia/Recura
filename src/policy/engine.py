"""Deterministic policy engine (spec §6).

No LLM involvement anywhere in this module. It evaluates `policy.yaml` - a contract a
merchant could read and sign - and returns pass/block with a human-readable reason for
every rule considered.

A blocked action is EVIDENCE, not an error. Blocks are written to the ledger and the
count of refusals is a headline metric (section 6, section 8).

Two rule kinds:
  - blocking     : the action may not happen at all
  - modifying    : the action may happen, but not as proposed (quiet hours shift the
                   send time forward rather than cancelling the nudge outright)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import yaml

from ..market import get_market
from ..models import (
    ActionType,
    BlockedRule,
    Channel,
    Decision,
    FailureClass,
    PolicyVerdict,
)
from ..resources import data_path

POLICY_PATH = data_path("policy.yaml")
# The contract the benchmark runs under, frozen. policy.yaml follows the law as it changes;
# this copy does not, so `make eval` cannot move when a new rule lands in the live contract.
BENCHMARK_POLICY_PATH = data_path("config", "benchmark_policy.yaml")

CONTACT_ACTIONS = {ActionType.NUDGE, ActionType.ESCALATE_HUMAN}
RETRY_ACTIONS = {ActionType.RETRY_NOW, ActionType.RETRY_SCHEDULED, ActionType.SWITCH_METHOD}
# A nudge whose purpose is to ask for consent again. Only another system proposes one,
# through the contract check; Recura's own loop never does.
CONSENT_REQUEST = "consent_request"


@lru_cache(maxsize=4)
def load_policy(path: str | None = None) -> dict:
    with Path(path or POLICY_PATH).open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_benchmark_policy() -> dict:
    """The frozen contract `make eval`, `make replay` and `make validate` run under."""
    return load_policy(str(BENCHMARK_POLICY_PATH))


@dataclass(frozen=True)
class ReservePay:
    """The UPI Reserve Pay block a debit would draw on, as the merchant last saw it."""

    remaining_paise: int
    expires_at: datetime
    revoked: bool = False


@dataclass(frozen=True)
class EpisodeState:
    """Everything the policy engine needs to know. All observable."""

    event_id: str
    episode_started_at: datetime
    attempts_made: int = 0
    attempts_this_mandate_cycle: int = 0
    contacts_last_7d: int = 0
    last_contact_at: datetime | None = None
    consented_channels: tuple[Channel, ...] = ()
    opted_out: bool = False
    paid: bool = False
    disputed: bool = False
    late_authorised: bool = False
    pre_debit_notice_sent_at: datetime | None = None
    merchant_actions_today: int = 0
    escalations_today: int = 0
    broken_promise_to_pay: bool = False
    merchant_spend_today_paise: int = 0
    action_cost_paise: int = 0
    # The payment method of the failed attempt (upi, card, emandate, ...). Read only by
    # rules that apply to one rail, such as NPCI's UPI AutoPay limits.
    method: str | None = None
    # When the customer opted out, if known. A consent request is judged against it.
    opted_out_at: datetime | None = None
    # The UPI Reserve Pay block this debit draws on, when it draws on one.
    reserve_pay: ReservePay | None = None


@dataclass
class RuleOutcome:
    blocked: BlockedRule | None = None
    modified: dict[str, Any] = field(default_factory=dict)
    requires: ActionType | None = None    # this rule MANDATES an action


@dataclass(frozen=True)
class Ctx:
    decision: Decision
    state: EpisodeState
    policy: dict
    now: datetime


def _block(rule_id: str, reason: str) -> BlockedRule:
    return BlockedRule(rule_id=rule_id, reason=reason)


Rule = Callable[[Ctx], RuleOutcome]
_RULES: list[tuple[str, Rule, tuple[str, ...]]] = []


def rule(rule_id: str, needs: tuple[str, ...] = ()):
    """Register a rule. `needs` is the policy key path the rule reads, when a contract may
    leave it out: a contract without that key does not contain the rule at all, so it is
    neither evaluated nor listed. The rules every contract has declare nothing."""
    def wrap(fn: Rule) -> Rule:
        _RULES.append((rule_id, fn, needs))
        return fn
    return wrap


def _has(policy: dict, path: tuple[str, ...]) -> bool:
    node: Any = policy
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    return True


def _hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def _in_quiet_hours(at: datetime, start: time, end: time,
                    tz: ZoneInfo | None = None) -> bool:
    """Quiet window wraps midnight: 19:00 -> 09:00.

    Evaluated in the MARKET's timezone, not a hardcoded IST. Getting this wrong sends
    a message at 03:00 local while believing the rule was honoured.
    """
    t = at.astimezone(tz or get_market().timezone).time()
    return t >= start or t < end


def _next_allowed(at: datetime, end: time, tz: ZoneInfo | None = None) -> datetime:
    at = at.astimezone(tz or get_market().timezone)
    candidate = at.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if candidate <= at:
        candidate += timedelta(days=1)
    return candidate


def _scheduled_at(ctx: Ctx) -> datetime:
    value = ctx.decision.params.get("scheduled_at")
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return ctx.now


# --------------------------------------------------------------------------
# Episode stop conditions - checked first; nothing proceeds past a stop.
# --------------------------------------------------------------------------


@rule("episode.stop_on_payment")
def _stop_on_payment(ctx: Ctx) -> RuleOutcome:
    if ctx.policy["episode"]["stop_on_payment"] and ctx.state.paid:
        return RuleOutcome(_block("episode.stop_on_payment",
                                       "Customer has already paid; the episode is closed."))
    return RuleOutcome()


@rule("episode.stop_on_late_authorisation")
def _stop_on_late_auth(ctx: Ctx) -> RuleOutcome:
    if ctx.policy["episode"].get("stop_on_late_authorisation") and ctx.state.late_authorised:
        return RuleOutcome(_block(
            "episode.stop_on_late_authorisation",
            "Late authorisation: payment.authorized arrived after the failure, so the "
            "money is already in. Contacting this customer would be a false dunning."))
    return RuleOutcome()


def _is_consent_request(ctx: Ctx) -> bool:
    return (ctx.decision.action is ActionType.NUDGE
            and ctx.decision.params.get("purpose") == CONSENT_REQUEST)


@rule("episode.stop_on_opt_out")
def _stop_on_opt_out(ctx: Ctx) -> RuleOutcome:
    # Asking an opted-out customer for consent again is what the TRAI bar governs
    # (contact.reconsent_after_opt_out_days), so it is judged there, not refused here.
    # A contract without that rule keeps the plain stop.
    if _is_consent_request(ctx) and _has(ctx.policy, ("contact", "reconsent_after_opt_out_days")):
        return RuleOutcome()
    if ctx.policy["episode"]["stop_on_opt_out"] and ctx.state.opted_out:
        return RuleOutcome(_block("episode.stop_on_opt_out",
                                       "Customer has opted out of contact."))
    return RuleOutcome()


@rule("episode.stop_on_dispute")
def _stop_on_dispute(ctx: Ctx) -> RuleOutcome:
    if ctx.policy["episode"]["stop_on_dispute"] and ctx.state.disputed:
        return RuleOutcome(_block("episode.stop_on_dispute",
                                       "A dispute is open on this payment."))
    return RuleOutcome()


@rule("episode.max_days")
def _max_days(ctx: Ctx) -> RuleOutcome:
    limit = ctx.policy["episode"]["max_days"]
    age = (ctx.now - ctx.state.episode_started_at).days
    if age > limit:
        return RuleOutcome(_block(
            "episode.max_days",
            f"Episode is {age} days old; the policy limit is {limit} days."))
    return RuleOutcome()


# --------------------------------------------------------------------------
# Triage - a merchant integration bug must never reach a customer.
# --------------------------------------------------------------------------


@rule("retry.forbidden_for_recoverability")
def _forbidden_recoverability(ctx: Ctx) -> RuleOutcome:
    forbidden = set(ctx.policy["retry"].get("forbidden_for_recoverability", []))
    if ctx.decision.action is ActionType.ESCALATE_HUMAN:
        return RuleOutcome()  # escalation is the CORRECT response to a config bug
    if ctx.decision.recoverability.value in forbidden:
        return RuleOutcome(_block(
            "retry.forbidden_for_recoverability",
            f"{ctx.decision.recoverability.value}: not a customer-recoverable failure. "
            "Only escalation to a human is permitted."))
    return RuleOutcome()


@rule("retry.forbidden_for_classes")
def _forbidden_classes(ctx: Ctx) -> RuleOutcome:
    forbidden = set(ctx.policy["retry"]["forbidden_for_classes"])
    if ctx.decision.action in RETRY_ACTIONS and ctx.decision.failure_class.value in forbidden:
        if (ctx.decision.action is ActionType.SWITCH_METHOD
                and ctx.decision.failure_class is FailureClass.INSTRUMENT_INVALID):
            return RuleOutcome()  # switching rails IS the remedy for a dead instrument
        return RuleOutcome(_block(
            "retry.forbidden_for_classes",
            f"Retrying a {ctx.decision.failure_class.value} cannot succeed and "
            "consumes an attempt."))
    return RuleOutcome()


# --------------------------------------------------------------------------
# Retry limits
# --------------------------------------------------------------------------


@rule("retry.max_attempts_per_episode")
def _max_attempts(ctx: Ctx) -> RuleOutcome:
    limit = ctx.policy["retry"]["max_attempts_per_episode"]
    if ctx.decision.action in RETRY_ACTIONS and ctx.state.attempts_made >= limit:
        return RuleOutcome(_block(
            "retry.max_attempts_per_episode",
            f"Already made {ctx.state.attempts_made} of {limit} permitted attempts."))
    return RuleOutcome()


@rule("retry.max_attempts_per_mandate_cycle")
def _max_mandate_attempts(ctx: Ctx) -> RuleOutcome:
    limit = ctx.policy["retry"]["max_attempts_per_mandate_cycle"]
    # A mandate cycle only exists on a mandate. This rule previously applied to every
    # source type, so 4,336 of the run's "actions blocked" - 52% of the headline figure -
    # were payment and checkout retries blocked by a mandate-cycle limit that has no
    # meaning for them. The generic per-episode ceiling is `retry.max_attempts_per_episode`.
    if ctx.decision.params.get("source_type") != "mandate":
        return RuleOutcome()
    if ctx.decision.action in RETRY_ACTIONS and ctx.state.attempts_this_mandate_cycle >= limit:
        return RuleOutcome(_block(
            "retry.max_attempts_per_mandate_cycle",
            f"Mandate cycle already has {ctx.state.attempts_this_mandate_cycle} "
            f"of {limit} permitted debit attempts."))
    return RuleOutcome()


@rule("retry.pre_debit_notification_hours")
def _pre_debit_notice(ctx: Ctx) -> RuleOutcome:
    """RBI Digital Payments - E-Mandate Framework, 2026 (21 Apr 2026).

    A mandate debit requires a pre-debit notification at least 24h beforehand.
    Retrying without one is a regulatory breach, not merely bad practice.
    """
    hours = ctx.policy["retry"]["pre_debit_notification_hours"]
    is_mandate_debit = (
        ctx.decision.action in RETRY_ACTIONS
        and ctx.decision.params.get("source_type") == "mandate"
    )
    if not is_mandate_debit:
        return RuleOutcome()
    sent = ctx.state.pre_debit_notice_sent_at
    if sent is None:
        return RuleOutcome(_block(
            "retry.pre_debit_notification_hours",
            f"E-mandate debit requires a pre-debit notice {hours}h in advance "
            "(RBI E-Mandate Framework 2026); none has been sent."))
    elapsed = (ctx.now - sent).total_seconds() / 3600.0
    if elapsed < hours:
        return RuleOutcome(_block(
            "retry.pre_debit_notification_hours",
            f"Pre-debit notice sent {elapsed:.1f}h ago; {hours}h required."))
    return RuleOutcome()


def _is_upi_autopay_debit(ctx: Ctx) -> bool:
    # A Reserve Pay debit is held to these too. The block is the caller's word, and a
    # caller's word may only tighten a verdict, never take a rule away.
    return (ctx.decision.action in (ActionType.RETRY_NOW, ActionType.RETRY_SCHEDULED)
            and ctx.decision.params.get("source_type") == "mandate"
            and (ctx.state.method or "").lower() == "upi")


def _peak_window(ctx: Ctx, at: datetime) -> list[tuple[dict, datetime]]:
    """The AutoPay peak window `at` falls in, if any, and when it clears."""
    for window in ctx.policy.get("retry", {}).get("upi_autopay", {}).get("peak_hours", []):
        start, end = _hhmm(window["start"]), _hhmm(window["end"])
        if start <= at.time() < end:
            return [(window, at.replace(hour=end.hour, minute=end.minute, second=0,
                                        microsecond=0))]
    return []


@rule("retry.upi_autopay.peak_hours", needs=("retry", "upi_autopay", "peak_hours"))
def _upi_autopay_off_peak(ctx: Ctx) -> RuleOutcome:
    """NPCI UPI Consolidated Circular v1.0 (18 Sep 2026), section 12.8: AutoPay mandate
    executions are "to be initiated in non-peak hours". Peak hours are those Annexure A
    says are "currently observed": 10:00-13:00 and 17:00-21:30.

    The clause binds the initiating PSP, not the merchant. So a scheduled retry is moved
    to the end of the window rather than refused, and only a retry asked for NOW, inside
    a window, is blocked: the PSP would have to hold it anyway.
    """
    if not _is_upi_autopay_debit(ctx):
        return RuleOutcome()
    tz = get_market().timezone
    at = (ctx.now if ctx.decision.action is ActionType.RETRY_NOW
          else _scheduled_at(ctx)).astimezone(tz)
    for window, clears in _peak_window(ctx, at):
        if ctx.decision.action is ActionType.RETRY_NOW:
            return RuleOutcome(_block(
                "retry.upi_autopay.peak_hours",
                f"UPI AutoPay debits are initiated outside NPCI's peak hours, and "
                f"{at:%H:%M} is inside {window['start']}-{window['end']}; the initiating "
                f"PSP would hold it until {window['end']}. Schedule it for then."))
        return RuleOutcome(modified={
            "scheduled_at": clears,
            "_upi_peak_shift": f"{at.isoformat()} -> {clears.isoformat()}",
        })
    return RuleOutcome()


@rule("retry.upi_autopay.max_attempts_per_sequence",
      needs=("retry", "upi_autopay", "max_attempts_per_sequence"))
def _upi_autopay_attempts(ctx: Ctx) -> RuleOutcome:
    """NPCI UPI Consolidated Circular v1.0, section 12.8: "Maximum of 1 attempt and 3
    retries per mandate (per sequence number) shall be permitted."

    `retry.max_attempts_per_mandate_cycle` is stricter today, so this binds only in a
    contract that raises that cap. It is here so that raising it can never cross NPCI's.
    """
    if not _is_upi_autopay_debit(ctx):
        return RuleOutcome()
    limit = ctx.policy["retry"]["upi_autopay"]["max_attempts_per_sequence"]
    made = ctx.state.attempts_this_mandate_cycle
    if made >= limit:
        return RuleOutcome(_block(
            "retry.upi_autopay.max_attempts_per_sequence",
            f"This mandate's sequence has had {made} debit attempts; NPCI permits "
            f"{limit} (one attempt and three retries) per sequence number."))
    return RuleOutcome()


def _in_market_zone(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=get_market().timezone)


@rule("retry.upi_reserve_pay.debit_within_block",
      needs=("retry", "upi_reserve_pay", "debit_within_block"))
def _reserve_pay_block(ctx: Ctx) -> RuleOutcome:
    """NPCI UPI Consolidated Circular v1.0 (18 Sep 2026), section 16, UPI Reserve Pay.

    Funds stay blocked "till the time mandate is expired, revoked or the mandate amount
    is exhausted" (16.3), and "the current block limits (unutilized) are always checked
    before initiating a debit" (16.8). A debit is judged at the later of now and its
    scheduled time, against the block as the caller last saw it. A pass for a scheduled
    debit is provisional: the block can change before it runs, so check again then.
    """
    block = ctx.state.reserve_pay
    if block is None or ctx.decision.action not in (ActionType.RETRY_NOW,
                                                     ActionType.RETRY_SCHEDULED):
        return RuleOutcome()
    rule_id = "retry.upi_reserve_pay.debit_within_block"
    now = _in_market_zone(ctx.now)
    at = (now if ctx.decision.action is ActionType.RETRY_NOW
          else max(now, _in_market_zone(_scheduled_at(ctx))))
    if ctx.decision.action is ActionType.RETRY_SCHEDULED and _is_upi_autopay_debit(ctx):
        # The AutoPay rule moves a debit out of a peak window; judge it where it will run.
        for _window, clears in _peak_window(ctx, at.astimezone(get_market().timezone)):
            at = clears
    expires = _in_market_zone(block.expires_at)
    if block.revoked:
        return RuleOutcome(_block(rule_id, "The customer revoked this UPI Reserve Pay "
                                  "block; no debit may be drawn on it."))
    if at >= expires:
        return RuleOutcome(_block(rule_id, f"This UPI Reserve Pay block expired at "
                                  f"{expires.isoformat()}; a debit at "
                                  f"{at.isoformat()} has no block to draw on."))
    amount = int(ctx.decision.params.get("amount_paise", 0))
    if block.remaining_paise == 0 or amount > block.remaining_paise:
        return RuleOutcome(_block(
            rule_id, f"A debit of Rs {amount / 100:.2f} does not fit the Rs "
                     f"{block.remaining_paise / 100:.2f} left unused on this UPI Reserve "
                     f"Pay block (NPCI circular, section 16.8)."))
    return RuleOutcome()


# --------------------------------------------------------------------------
# Contact limits
# --------------------------------------------------------------------------


@rule("contact.max_per_customer_per_7d")
def _max_contacts(ctx: Ctx) -> RuleOutcome:
    limit = ctx.policy["contact"]["max_per_customer_per_7d"]
    if ctx.decision.action in CONTACT_ACTIONS and ctx.state.contacts_last_7d >= limit:
        return RuleOutcome(_block(
            "contact.max_per_customer_per_7d",
            f"Customer already contacted {ctx.state.contacts_last_7d} times in 7 days "
            f"(limit {limit})."))
    return RuleOutcome()


@rule("contact.min_hours_between")
def _min_gap(ctx: Ctx) -> RuleOutcome:
    hours = ctx.policy["contact"]["min_hours_between"]
    if ctx.decision.action not in CONTACT_ACTIONS or ctx.state.last_contact_at is None:
        return RuleOutcome()
    elapsed = (ctx.now - ctx.state.last_contact_at).total_seconds() / 3600.0

    # A contact is recorded at the time it is SCHEDULED to reach the customer, which can
    # be later than the clock of a subsequent decision. That makes `elapsed` negative, and
    # the audit trail used to say things like "Last contact was -28.7h ago" in 155 entries.
    # The block is still correct - a contact that has not landed yet is certainly inside
    # the minimum gap - but the reason a merchant reads has to make sense.
    if elapsed < 0:
        return RuleOutcome(_block(
            "contact.min_hours_between",
            f"A contact is already scheduled {abs(elapsed):.1f}h from now; "
            f"{hours}h minimum between contacts."))
    if elapsed < hours:
        return RuleOutcome(_block(
            "contact.min_hours_between",
            f"Last contact was {elapsed:.1f}h ago; {hours}h minimum between contacts."))
    return RuleOutcome()


@rule("contact.require_consent")
def _consent(ctx: Ctx) -> RuleOutcome:
    needs = set(ctx.policy["contact"]["require_consent"])
    if ctx.decision.action is not ActionType.NUDGE or _is_consent_request(ctx):
        return RuleOutcome()  # asking for consent cannot itself require consent
    channel = ctx.decision.params.get("channel")
    if channel in needs and channel not in {c.value for c in ctx.state.consented_channels}:
        return RuleOutcome(_block(
            "contact.require_consent",
            f"No consent on record for {channel}."))
    return RuleOutcome()


@rule("contact.reconsent_after_opt_out_days",
      needs=("contact", "reconsent_after_opt_out_days"))
def _reconsent_bar(ctx: Ctx) -> RuleOutcome:
    """TRAI TCCCPR (Second Amendment) Regulations, 2025, Schedule-I item 4(2)(g): after a
    customer revokes consent, "the Sender shall be allowed to re-acquire consent of such
    customer only after ninety (90) days".

    An opt-out at an unknown time cannot be checked, and an unchecked bar is a block.
    """
    if not _is_consent_request(ctx) or not ctx.state.opted_out:
        return RuleOutcome()
    days = ctx.policy["contact"]["reconsent_after_opt_out_days"]
    at = ctx.state.opted_out_at
    if at is None:
        return RuleOutcome(_block(
            "contact.reconsent_after_opt_out_days",
            f"Cannot check: the customer opted out at an unknown time, and consent may be "
            f"sought again only {days} days after an opt-out (TRAI TCCCPR, 2025)."))
    waited = ctx.now - at
    if waited < timedelta(days=days):
        return RuleOutcome(_block(
            "contact.reconsent_after_opt_out_days",
            f"The customer opted out {waited.days} days ago; consent may be sought again "
            f"only after {days} days (TRAI TCCCPR, 2025)."))
    return RuleOutcome()


@rule("contact.require_registered_template")
def _template(ctx: Ctx) -> RuleOutcome:
    """TRAI DLT: commercial messaging requires a registered template."""
    needs = set(ctx.policy["contact"].get("require_registered_template", []))
    if ctx.decision.action is not ActionType.NUDGE:
        return RuleOutcome()
    if ctx.decision.params.get("channel") in needs and not ctx.decision.params.get("template_id"):
        return RuleOutcome(_block(
            "contact.require_registered_template",
            "TRAI DLT requires a registered template id for this channel; "
            "free-form copy may not be sent."))
    return RuleOutcome()


@rule("contact.quiet_hours")
def _quiet_hours(ctx: Ctx) -> RuleOutcome:
    """MODIFYING rule: shift the send forward rather than cancelling it.

    Window is 09:00-19:00 IST: inside RBI's 08:00-19:00 for recovery contact (2026
    recovery directions, para 454Y(4) / 100Y(4), in force 1 January 2027, and before
    that the 2025 Directions' para 445; see policy.yaml's provenance). Silent retries
    are exempt - they do not disturb anyone.
    """
    if ctx.decision.action not in CONTACT_ACTIONS:
        return RuleOutcome()
    cfg = ctx.policy["contact"]["quiet_hours"]
    start, end = _hhmm(cfg["start"]), _hhmm(cfg["end"])
    tz = get_market(cfg.get("tz_market", "IN")).timezone
    at = _scheduled_at(ctx)
    if _in_quiet_hours(at, start, end, tz):
        shifted = _next_allowed(at, end, tz)
        return RuleOutcome(modified={
            "scheduled_at": shifted,
            "_quiet_hours_shift": f"{at.isoformat()} -> {shifted.isoformat()}",
        })
    return RuleOutcome()


# --------------------------------------------------------------------------
# Merchant budgets
# --------------------------------------------------------------------------


@rule("merchant.daily_action_budget")
def _action_budget(ctx: Ctx) -> RuleOutcome:
    limit = ctx.policy["merchant"]["daily_action_budget"]
    if ctx.decision.action is ActionType.NO_ACTION:
        return RuleOutcome()
    if ctx.state.merchant_actions_today >= limit:
        return RuleOutcome(_block(
            "merchant.daily_action_budget",
            f"Merchant daily action budget exhausted ({ctx.state.merchant_actions_today}/{limit})."))
    return RuleOutcome()


@rule("merchant.daily_spend_cap_paise")
def _spend_cap(ctx: Ctx) -> RuleOutcome:
    limit = ctx.policy["merchant"]["daily_spend_cap_paise"]
    projected = ctx.state.merchant_spend_today_paise + ctx.state.action_cost_paise
    if ctx.decision.action is not ActionType.NO_ACTION and projected > limit:
        return RuleOutcome(_block(
            "merchant.daily_spend_cap_paise",
            f"Action would take today's spend to {projected} paise, over the "
            f"{limit} paise cap."))
    return RuleOutcome()


@rule("escalation.after_broken_promise_to_pay")
def _broken_promise(ctx: Ctx) -> RuleOutcome:
    """A broken promise-to-pay ends automated chasing.

    The customer engaged, was given a window, and it closed unpaid. Continuing to send
    automated messages at that point is the behaviour collections regulation exists to
    prevent; the case belongs with a human.
    """
    if not ctx.policy["escalation"].get("after_broken_promise_to_pay"):
        return RuleOutcome()
    if not ctx.state.broken_promise_to_pay:
        return RuleOutcome()
    if ctx.decision.action in (ActionType.ESCALATE_HUMAN, ActionType.NO_ACTION):
        return RuleOutcome()
    return RuleOutcome(_block(
        "escalation.after_broken_promise_to_pay",
        "Promise-to-pay window closed unpaid; this case must go to a human rather "
        "than receive further automated contact."))


@rule("escalation.max_per_day")
def _escalation_capacity(ctx: Ctx) -> RuleOutcome:
    """Human review is a finite resource. Exceeding it is not a policy nicety."""
    limit = ctx.policy["escalation"].get("max_per_day")
    if limit is None or ctx.decision.action is not ActionType.ESCALATE_HUMAN:
        return RuleOutcome()
    if ctx.state.escalations_today >= limit:
        return RuleOutcome(_block(
            "escalation.max_per_day",
            f"Human review capacity for today is spent "
            f"({ctx.state.escalations_today}/{limit} cases)."))
    return RuleOutcome()


@rule("escalation.to_human_above_paise")
def _escalation_threshold(ctx: Ctx) -> RuleOutcome:
    """High-value cases must go to a human rather than be handled automatically."""
    threshold = ctx.policy["escalation"]["to_human_above_paise"]
    amount = int(ctx.decision.params.get("amount_paise", 0))
    if amount > threshold and ctx.decision.action not in (
        ActionType.ESCALATE_HUMAN, ActionType.NO_ACTION
    ):
        return RuleOutcome(
            _block("escalation.to_human_above_paise",
                   f"Amount {amount} paise exceeds the {threshold} paise automation "
                   "ceiling; must be escalated to a human."),
            requires=ActionType.ESCALATE_HUMAN)
    return RuleOutcome()


# --------------------------------------------------------------------------


def is_blocked(decision: Decision, verdict: PolicyVerdict) -> bool:
    """Did the contract stop an action the arithmetic wanted?

    A refusal is not a block. `run_episode` records NO_ACTION before it looks at the
    verdict, and a preview has to read the pair the same way - otherwise doing nothing
    about a merchant's own integration bug is reported as an action the policy refused.
    Lives here, not in `agent.py`, so the contract check can answer without importing the
    decision stack.
    """
    return decision.action is not ActionType.NO_ACTION and not verdict.allowed


def evaluate(decision: Decision, state: EpisodeState, now: datetime,
             policy: dict | None = None) -> PolicyVerdict:
    """Evaluate every rule. Deterministic, total, and never raises on policy grounds."""
    ctx = Ctx(decision=decision, state=state, policy=policy or load_policy(), now=now)
    evaluated: list[str] = []
    blocked: list[BlockedRule] = []
    modified: dict[str, Any] = {}
    modified_by: list[str] = []
    required: ActionType | None = None

    for rule_id, fn, needs in _RULES:
        if not _has(ctx.policy, needs):
            continue
        evaluated.append(rule_id)
        outcome = fn(ctx)
        if outcome.blocked is not None:
            blocked.append(outcome.blocked)
        if outcome.modified:
            modified.update(outcome.modified)
            modified_by.append(rule_id)
        if outcome.requires is not None:
            required = outcome.requires

    return PolicyVerdict(
        allowed=not blocked,
        rules_evaluated=tuple(evaluated),
        rules_blocked=tuple(blocked),
        modified_params=modified or None,
        rules_modified=tuple(modified_by),
        required_action=required,
    )


def rule_ids(policy: dict | None = None) -> tuple[str, ...]:
    """The rules a contract contains: policy.yaml's when none is given."""
    contract = policy if policy is not None else load_policy()
    return tuple(rid for rid, _, needs in _RULES if _has(contract, needs))
