"""Which rules a verdict could not check, because nobody recorded the facts they need.

The contract check answers from the facts it is given. A gate an agent can call, such as
the `recura` command or the MCP server, must not take those facts from the agent: an
agent that wants a yes would say the customer consented and has not paid. So those
surfaces pass only the proposal, read what they can from operator records, and treat
every other fact as unknown.

An unknown fact must never become "allowed". This module lists, for one proposal, the
rules whose facts are unknown, and turns a verdict into one of three answers:

    blocked        a rule that could be checked refused it
    cannot_check   nothing checkable refused it, but these rules could not be checked
    allowed        every rule that applies was checked, and none refused it

A block by a rule whose facts are unknown is not reported as a block: with no facts it
proves nothing either way. Its rule is listed as unchecked instead.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..models import ActionType, BlockedRule, Channel, SourceType
from .check import ReservePayBlock, require_reserve_pay_debit
from .engine import CONTACT_ACTIONS, RETRY_ACTIONS, load_policy, rule_ids

Answer = Literal["allowed", "blocked", "cannot_check"]

# The facts a rule reads about the customer, the episode or the merchant's day.
CONTACT_HISTORY = "contact history"
CONSENT = "consent"
OPT_OUT = "opt-out"
OPT_OUT_TIME = "opt-out time"
ATTEMPTS = "debit attempts in this episode"
CYCLE_ATTEMPTS = "debit attempts on this mandate sequence"
PRE_DEBIT = "pre-debit notice"
COUNTERS = "the merchant's actions, spend and escalations today"
PAID = "whether it has been paid"
DISPUTED = "whether it is disputed"
LATE_AUTH = "whether a late authorisation arrived"
BROKEN_PROMISE = "whether a promise to pay was broken"

# Facts a record can prove true but never false: a payment, dispute, late authorisation
# or broken promise on record is known; with no record, the fact stays unknown.
PROVEN_ONLY = {"paid": PAID, "disputed": DISPUTED, "late_authorised": LATE_AUTH,
               "broken_promise_to_pay": BROKEN_PROMISE}


def _acts(a: ActionType, _: dict) -> bool:
    return a is not ActionType.NO_ACTION


def _contacts(a: ActionType, _: dict) -> bool:
    return a in CONTACT_ACTIONS


def _nudges_needing_consent(a: ActionType, p: dict) -> bool:
    needs = set(load_policy()["contact"]["require_consent"])
    return (a is ActionType.NUDGE and p.get("purpose") != "consent_request"
            and p.get("channel") in needs)


def _retries(a: ActionType, _: dict) -> bool:
    return a in RETRY_ACTIONS


def _mandate_retries(a: ActionType, p: dict) -> bool:
    return a in RETRY_ACTIONS and p.get("source_type") == "mandate"


def _automated(a: ActionType, _: dict) -> bool:
    return a not in (ActionType.NO_ACTION, ActionType.ESCALATE_HUMAN)


def _escalates(a: ActionType, _: dict) -> bool:
    return a is ActionType.ESCALATE_HUMAN


def _asks_consent(a: ActionType, p: dict) -> bool:
    return a is ActionType.NUDGE and p.get("purpose") == "consent_request"


# rule id -> (the fact it reads, when the rule reads it)
FACT_RULES: dict[str, tuple[str, Callable[[ActionType, dict], bool]]] = {
    "episode.stop_on_payment": (PAID, _acts),
    "episode.stop_on_dispute": (DISPUTED, _acts),
    "episode.stop_on_late_authorisation": (LATE_AUTH, _acts),
    "episode.stop_on_opt_out": (OPT_OUT, lambda a, p: _acts(a, p) and not _asks_consent(a, p)),
    "escalation.after_broken_promise_to_pay": (BROKEN_PROMISE, _automated),
    "contact.require_consent": (CONSENT, _nudges_needing_consent),
    "contact.reconsent_after_opt_out_days": (OPT_OUT_TIME, _asks_consent),
    "contact.max_per_customer_per_7d": (CONTACT_HISTORY, _contacts),
    "contact.min_hours_between": (CONTACT_HISTORY, _contacts),
    "retry.max_attempts_per_episode": (ATTEMPTS, _retries),
    "retry.max_attempts_per_mandate_cycle": (CYCLE_ATTEMPTS, _mandate_retries),
    "retry.upi_autopay.max_attempts_per_sequence": (CYCLE_ATTEMPTS, _mandate_retries),
    "retry.pre_debit_notification_hours": (PRE_DEBIT, _mandate_retries),
    "merchant.daily_action_budget": (COUNTERS, _acts),
    "merchant.daily_spend_cap_paise": (COUNTERS, _acts),
    "escalation.max_per_day": (COUNTERS, _escalates),
}


_RULE_OF = {fact: rule_id for rule_id, (fact, _) in FACT_RULES.items()
            if fact in PROVEN_ONLY.values()}


def _enabled(policy: dict | None, rule_id: str) -> bool:
    """Whether the contract switches a rule on. Each of these rules is named by its key."""
    node = policy if policy is not None else load_policy()
    for key in rule_id.split("."):
        if not isinstance(node, dict):
            return False
        node = node.get(key)
    return bool(node)


class Unchecked(BaseModel):
    rule_id: str
    needs: str


class GateAnswer(BaseModel):
    """A verdict as a surface that takes no customer facts must give it."""

    answer: Answer
    allowed: bool                       # true only when answer is "allowed"
    blocked_by: tuple[BlockedRule, ...]
    unchecked: tuple[Unchecked, ...]
    send_at: str | None = None          # ISO time, when the contract moved the time

    def summary(self) -> str:
        if self.answer == "blocked":
            return "BLOCKED: " + " ".join(f"[{b.rule_id}] {b.reason}" for b in self.blocked_by)
        if self.answer == "cannot_check":
            needs = sorted({u.needs for u in self.unchecked})
            return ("CANNOT CHECK: no record of " + "; ".join(needs)
                    + ". Nothing checkable refused it; this is not an allowance.")
        return "ALLOWED" + (f", at {self.send_at}" if self.send_at else "")


def recorded_facts(*, records_kept: bool, mandate_id: str | None,
                   sequence: int | None) -> frozenset[str]:
    """The facts operator records supply for a proposal, when a database is kept."""
    if not records_kept:
        return frozenset()
    known = {CONTACT_HISTORY, CONSENT, OPT_OUT, OPT_OUT_TIME, ATTEMPTS, COUNTERS}
    if mandate_id:
        known.add(PRE_DEBIT)
        if sequence is not None:
            known.add(CYCLE_ATTEMPTS)
    return frozenset(known)


def unchecked_rules(action: ActionType, params: dict, known: frozenset[str],
                    policy: dict | None = None) -> tuple[Unchecked, ...]:
    live = set(rule_ids(policy))
    return tuple(Unchecked(rule_id=rule_id, needs=fact)
                 for rule_id, (fact, applies) in FACT_RULES.items()
                 if rule_id in live and fact not in known and applies(action, params))


def answer(blocked: tuple[BlockedRule, ...], send_at: datetime | None,
           unchecked: tuple[Unchecked, ...]) -> GateAnswer:
    unknown = {u.rule_id for u in unchecked}
    real = tuple(b for b in blocked if b.rule_id not in unknown)
    if real:
        kind: Answer = "blocked"
    elif unchecked:
        kind = "cannot_check"
    else:
        kind = "allowed"
    return GateAnswer(answer=kind, allowed=kind == "allowed", blocked_by=real,
                      unchecked=unchecked,
                      send_at=send_at.isoformat() if send_at and kind != "blocked" else None)


class GateProposal(BaseModel):
    """What an agent may tell the gate: the action it proposes, and nothing about the
    customer. Customer facts come from operator records or stay unknown."""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=64)
    customer_id: str = Field(min_length=1, max_length=64)
    action: ActionType
    amount_paise: int = Field(ge=0)
    episode_started_at: datetime
    source_type: SourceType = "payment"
    failure_reason: str | None = Field(default=None, max_length=64)
    failure_source: str | None = Field(default=None, max_length=64)
    method: str | None = Field(default=None, max_length=32)
    mandate_id: str | None = Field(default=None, min_length=1, max_length=64)
    sequence: int | None = Field(default=None, ge=0)
    channel: Channel | None = None
    template_id: str | None = Field(default=None, max_length=64)
    scheduled_at: datetime | None = None
    purpose: Literal["recovery", "consent_request"] = "recovery"
    # The UPI Reserve Pay block the debit draws on. The proposer's word, so it can only
    # add the block rule's refusal: it lifts no other rule and answers no unknown fact.
    reserve_pay: ReservePayBlock | None = None

    @model_validator(mode="after")
    def _only_a_upi_mandate_debit_draws_on_a_block(self) -> GateProposal:
        if self.reserve_pay is not None:
            require_reserve_pay_debit(self.action, self.source_type, self.method,
                                      self.amount_paise)
        return self


def reserve_pay_block(remaining: int | None, expires: str | None,
                       revoked: bool) -> dict | None:
    """The Reserve Pay block a proposal names: all of it, or none of it."""
    if remaining is None and expires is None and not revoked:
        return None
    if remaining is None or expires is None or not expires.strip():
        raise ValueError("a Reserve Pay block needs both the remaining amount (paise) and "
                         "the expiry (ISO time)")
    return {"remaining_paise": remaining, "expires_at": datetime.fromisoformat(expires),
            "revoked": revoked}


def gate_check(proposal: GateProposal, now: datetime, log=None,
               policy: dict | None = None) -> GateAnswer:
    """Put a facts-free proposal to the contract. With `log` (a PolicyCheckLog) the
    question is recorded and the operator's records supply what they cover."""
    from .check import CANNOT_CHECK_RULE, ProposedAction, check  # check imports the engine

    # The caller states no consent of its own. With records, consent is the record's:
    # the caller's side of the intersection is every channel, so it narrows nothing.
    asked = ProposedAction(**proposal.model_dump(),
                           customer={"consented_channels": list(Channel)} if log else {})
    params = {"channel": proposal.channel.value if proposal.channel else None,
              "source_type": proposal.source_type, "purpose": proposal.purpose}
    known = recorded_facts(records_kept=log is not None, mandate_id=proposal.mandate_id,
                           sequence=proposal.sequence)
    if log is not None:
        # Only a fact the record proves true is known, and only while its rule is on:
        # a proven fact must add a refusal, never stand in for a rule that is switched
        # off (that would turn "cannot check" into "allowed").
        proven = log.records.episode_facts(proposal.customer_id, proposal.event_id, now)
        known |= {PROVEN_ONLY[name] for name in proven.proven()
                  if _enabled(policy, _RULE_OF[PROVEN_ONLY[name]])}
    unchecked = unchecked_rules(proposal.action, params, known, policy)
    # Known before the check runs, so the record says what the caller is told: an
    # unanswerable question is refused, holds no slot and gets no send time.
    result = check(asked, now, log, policy, tuple(u.rule_id for u in unchecked))
    blocked = tuple(b for b in result.blocked_by if b.rule_id != CANNOT_CHECK_RULE)
    return answer(blocked, result.send_at, unchecked)
