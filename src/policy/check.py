"""Ask the contract about an action another system wants to take.

Recura's own loop is not the only thing that contacts a customer about a failed payment.
A merchant's dunning tool does, their collections vendor does, a voice bot does. Each has
its own idea of the rules, and none of them can show afterwards that it kept to them.

This puts the same deterministic gate in front of any of them. The caller says what it
wants to do and what it knows about the customer; the contract in policy.yaml answers
allowed or blocked, with the rule and a reason a person can read, and the question and
the answer are written to a table the database refuses to update or delete.

    POST /policy/check                               may this action be taken?
    POST /policy/contacts                            this contact was made
    POST /policy/holds/{check_id}/release            this allowed contact will not be sent
    GET  /policy/customers/{customer_id}/contacts    every recorded contact, checked
                                                     against the contract
    Authorization: Bearer $RECURA_API_KEY on all of these

THE HISTORY IS RECORDED, NOT ONLY REPORTED
A gate that counts contacts from what the caller tells it is only as honest as the
caller. So a caller confirms each contact it actually made, and the check counts the
7-day window and the gap since the last contact from that record. When the caller's
figure and the record disagree, the stricter one is used and the reply says the caller
under-reported. A caller can make the answer more cautious; it cannot make it less.

The same goes for consent, opt-out, debit attempts, pre-debit notices and the merchant's
daily counters: they are read from operator records (src/policy/records.py) and the
gate's own count, and the caller's report can only tighten them.

A contact confirmed against an allowed check is "checked". A check covers only the
contact it was asked about: the same event and channel, made between the check and the
end of its hold. A contact confirmed without a check is still recorded and still
counted - a contact that skipped the gate is the one an auditor most needs to see - and
the contact record flags it.

AN ALLOWED CONTACT HOLDS ITS SLOT
Reading the record is not enough on its own: two senders that ask about the same
customer before either confirms would both be told yes. So a check that allows a contact
also holds that slot, from the time the contact was cleared for until HOLD_FOR after it.
Later checks count the hold as a contact, and a check refused only because of a hold
says so (`check.slot_held`) and names the check holding it. Confirming the contact
replaces the hold with the contact itself; a hold nobody confirms lapses. Checks for one
customer are answered one at a time, so the read and the hold cannot interleave.

A sender that is told yes and then decides not to send gives the slot back by releasing
the check that holds it. A release is a row in its own insert-only table, so the hold
stays as it was written and the release is evidence of the change of mind. From the
moment of the release the hold no longer counts. A hold that is already confirmed
cannot be released - the contact happened and stays one - and a hold that has lapsed or
been released answers so, and changes nothing. A contact confirmed against a released
check is refused (409); the caller records it again without the check_id, and it is
flagged as unchecked.

WHAT THIS DOES NOT DO
That one-at-a-time ordering is a lock in the server process. It holds for `make serve`,
which runs one process; a deployment with several workers needs the lock in the database
instead, a per-customer row lock once this moves off SQLite.

No model is involved anywhere on this path, and nothing here executes the action.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import uuid
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, Integer, MetaData, String, Table, Text, create_engine, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from ..act.costs import direct_cost_paise
from ..holdout import (
    HOLDOUT_REASON,
    HOLDOUT_RULE,
    Holdout,
    HoldoutUsed,
    holds_back,
    is_recovery,
)
from ..ledger import receipts
from ..ledger.store import make_append_only
from ..market import get_market
from ..models import (
    ActionType,
    BlockedRule,
    Channel,
    Decision,
    ErrorObject,
    PolicyVerdict,
    SourceType,
)
from ..policy.engine import (
    EpisodeState,
    ReservePay,
    _hhmm,
    _in_quiet_hours,
    evaluate,
    load_policy,
)
from ..policy.records import OperatorRecords, RecordsUsed, gate_counts_today
from ..taxonomy.mapping import classify

MAX_ID_LENGTH = 64
CONTACT_WINDOW = timedelta(days=7)
# A confirmation says a contact HAS happened. Allow for clock drift between the caller
# and us, and no more: a contact dated tomorrow is a plan, not a record.
MAX_CLOCK_SKEW = timedelta(minutes=5)
CONTACT_ACTIONS = frozenset({ActionType.NUDGE, ActionType.ESCALATE_HUMAN})
# How long an allowed contact keeps its slot past the time it was cleared for. Long
# enough to send one message and confirm it; short enough that a sender that asked and
# then never sent does not keep a customer from being contacted for the rest of the day.
HOLD_FOR = timedelta(minutes=15)
SLOT_HELD_RULE = "check.slot_held"
# Recorded in place of an allowance when a rule the contract passed reads a fact nobody
# recorded: the caller was told "cannot check", so the record must not say "allowed".
CANNOT_CHECK_RULE = "check.cannot_check"
MAX_REASON_LENGTH = 200
# Checks for one customer are serialised; checks for different customers mostly are not.
LOCK_STRIPES = 64

metadata = MetaData()

customer_locks = Table(
    "customer_locks", metadata,
    Column("customer_id", String(MAX_ID_LENGTH), primary_key=True),
)

policy_checks = Table(
    "policy_checks", metadata,
    Column("check_id", String(32), primary_key=True),
    Column("checked_at", String(40), nullable=False),
    Column("event_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("customer_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("action", String(24), nullable=False),
    Column("allowed", Integer, nullable=False),
    Column("blocked_rules", Text, nullable=False),
    Column("request", Text, nullable=False),        # what the caller said
    Column("history_used", Text, nullable=False),   # what the answer was based on
)

policy_contacts = Table(
    "policy_contacts", metadata,
    Column("contact_id", String(32), primary_key=True),
    Column("customer_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("event_id", String(MAX_ID_LENGTH), nullable=False),
    Column("channel", String(16), nullable=False),
    # UTC, so that the stored text sorts in time order whatever zone the caller used.
    Column("contacted_at", String(40), nullable=False),
    Column("recorded_at", String(40), nullable=False),
    # Unique: one allowed check is permission for one contact, not for a campaign.
    Column("check_id", String(32), unique=True),
    # The caller's own id for the message. Unique, so a retried confirmation is
    # recognised instead of counted twice.
    Column("contact_ref", String(MAX_ID_LENGTH), unique=True),
)

# A slot an allowed contact check holds. Never edited: a hold ends by being confirmed
# (a contact row cites its check_id) or by lapsing (expires_at passes).
policy_holds = Table(
    "policy_holds", metadata,
    Column("check_id", String(32), primary_key=True),
    Column("customer_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("due_at", String(40), nullable=False),       # UTC: when the contact may go
    Column("expires_at", String(40), nullable=False),   # UTC
)

# A hold given back by the sender that asked for it. Never edited: from `released_at` on
# the hold no longer counts, and the hold row itself stays as it was written.
policy_hold_releases = Table(
    "policy_hold_releases", metadata,
    # The primary key makes a second release of one hold impossible, not just unlikely.
    Column("check_id", String(32), primary_key=True),
    Column("released_at", String(40), nullable=False),   # UTC
    Column("reason", String(MAX_REASON_LENGTH)),
)


class _Request(BaseModel):
    # A misspelt field must be an error, not a silently ignored fact about the customer.
    model_config = ConfigDict(extra="forbid")


class CustomerState(_Request):
    """What the caller knows about this customer and this episode. All of it observable."""

    contacts_last_7d: int = Field(default=0, ge=0)
    last_contact_at: datetime | None = None
    consented_channels: tuple[Channel, ...] = ()
    opted_out: bool = False
    # When the customer opted out. Needed to judge a request for consent again.
    opted_out_at: datetime | None = None
    attempts_made: int = Field(default=0, ge=0)
    attempts_this_mandate_cycle: int = Field(default=0, ge=0)
    pre_debit_notice_sent_at: datetime | None = None
    paid: bool = False
    disputed: bool = False
    late_authorised: bool = False
    broken_promise_to_pay: bool = False
    merchant_actions_today: int = Field(default=0, ge=0)
    merchant_spend_today_paise: int = Field(default=0, ge=0)
    escalations_today: int = Field(default=0, ge=0)


class ReservePayBlock(_Request):
    """The UPI Reserve Pay block a debit would draw on, as the merchant last saw it:
    what is left unused, when it expires, and whether the customer revoked it."""

    remaining_paise: int = Field(ge=0)
    expires_at: datetime
    revoked: bool = False


def require_reserve_pay_debit(action: ActionType, source_type: str, method: str | None,
                              amount_paise: int) -> None:
    """Only a UPI mandate debit can draw on a Reserve Pay block."""
    if not (action in (ActionType.RETRY_NOW, ActionType.RETRY_SCHEDULED)
            and source_type == "mandate" and (method or "").lower() == "upi"
            and amount_paise > 0):
        raise ValueError("reserve_pay needs a UPI mandate debit: action RETRY_NOW or "
                         "RETRY_SCHEDULED, source_type mandate, method upi, and an "
                         "amount above zero")


class ProposedAction(_Request):
    event_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    customer_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    action: ActionType
    amount_paise: int = Field(ge=0)
    episode_started_at: datetime
    source_type: SourceType = "payment"
    # The gateway's reason for the failure. It decides whether this is the customer's
    # problem at all, and whether a retry can ever succeed.
    failure_reason: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    failure_source: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    # The rail the failed payment was on (upi, card, emandate, ...). Rules for one rail,
    # such as NPCI's UPI AutoPay limits, apply only when it is given.
    method: str | None = Field(default=None, max_length=32)
    # The mandate and its sequence number, for a mandate debit. With them, the attempt
    # count and the pre-debit notice are read from the operator's records.
    mandate_id: str | None = Field(default=None, min_length=1, max_length=MAX_ID_LENGTH)
    sequence: int | None = Field(default=None, ge=0)
    channel: Channel | None = None
    template_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    scheduled_at: datetime | None = None
    # "consent_request": this nudge asks the customer for consent again. Only a nudge can
    # be one, and only the check accepts it; Recura's own loop never proposes one.
    purpose: Literal["recovery", "consent_request"] = "recovery"
    # The UPI Reserve Pay block this debit draws on (NPCI circular, section 16). Only a
    # UPI mandate debit can carry one, and it can only add a refusal, never remove one.
    reserve_pay: ReservePayBlock | None = None
    customer: CustomerState = Field(default_factory=CustomerState)

    @model_validator(mode="after")
    def _only_a_nudge_asks_for_consent(self) -> ProposedAction:
        if self.purpose == "consent_request" and self.action is not ActionType.NUDGE:
            raise ValueError("purpose consent_request needs action NUDGE")
        if self.reserve_pay is not None:
            require_reserve_pay_debit(self.action, self.source_type, self.method,
                                      self.amount_paise)
        return self


class ConfirmedContact(_Request):
    """A contact the caller has made. Send it after the message goes, not before."""

    event_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    customer_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    channel: Channel
    contacted_at: datetime
    check_id: str | None = Field(default=None, max_length=32)
    contact_ref: str | None = Field(default=None, min_length=1, max_length=MAX_ID_LENGTH)


class HistoryUsed(BaseModel):
    """Which contact history the answer rests on, and whether the caller's matched."""

    caller_contacts_last_7d: int
    recorded_contacts_last_7d: int | None    # None: no record is being kept
    contacts_last_7d: int                    # the one the contract was given
    last_contact_at: datetime | None     # including slots other checks hold
    caller_under_reported: bool          # from confirmed contacts only, never from holds
    held_contacts: int = 0               # allowed by another check, not yet confirmed
    held_until: datetime | None = None   # when the last of those holds lapses
    # What the operator's records said, when records are kept (src/policy/records.py).
    records: RecordsUsed | None = None
    # The customer's arm, when the sender runs a measurement holdout (src/holdout.py).
    holdout: HoldoutUsed | None = None


class CheckResult(BaseModel):
    check_id: str
    checked_at: datetime
    allowed: bool
    blocked_by: tuple[BlockedRule, ...]
    # Set when the contract permits the contact but not at the proposed time.
    send_at: datetime | None = None
    # Set when the contract requires a different action, such as human review.
    required_action: ActionType | None = None
    rules_evaluated: int
    logged: bool
    history: HistoryUsed


class ContactRecorded(BaseModel):
    contact_id: str
    checked: bool                  # confirmed against an allowed check
    already_recorded: bool         # a repeat of an earlier confirmation; not counted again
    recorded_contacts_last_7d: int


class HoldReleased(BaseModel):
    check_id: str
    status: Literal["released", "already_lapsed", "already_released"]
    # When the slot was given back, or, for a hold that lapsed by itself, when it lapsed.
    at: datetime


class ContactEntry(BaseModel):
    """One recorded contact, judged against the contract as it stands."""

    contact_id: str
    event_id: str
    channel: Channel
    contacted_at: datetime
    check_id: str | None
    checked: bool
    breaches: tuple[str, ...]      # rule ids this contact broke, from the record alone


@dataclass(frozen=True)
class Hold:
    check_id: str
    due_at: datetime
    expires_at: datetime


class ContactRejected(Exception):
    """A confirmation that would make the record untrue. The message says why."""


class HoldNotFound(LookupError):
    """There is no check with that id."""


class HoldNotReleasable(Exception):
    """The check holds nothing that can be given back. The message says why."""


def _aware(value: datetime | None) -> datetime | None:
    """A time with no zone is read in the market's zone, as the importer reads it."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=get_market().timezone)


# A time, or the clock to read it from. The API passes the clock, so the time is read
# once the customer's turn is held and no earlier writer can be dated after it.
Now = datetime | Callable[[], datetime]


def _read(now: Now) -> datetime:
    return now() if callable(now) else now


def _stored(value: datetime) -> str:
    return _aware(value).astimezone(UTC).isoformat()


def verdict_for(proposal: ProposedAction, now: datetime,
                policy: dict | None = None) -> PolicyVerdict:
    """Put a proposed action to the contract. Pure: no clock, no storage."""
    error = (ErrorObject(reason=proposal.failure_reason, source=proposal.failure_source)
             if proposal.failure_reason else None)
    mapping = classify(error, proposal.source_type)
    scheduled = _aware(proposal.scheduled_at)

    params: dict = {"amount_paise": proposal.amount_paise,
                    "source_type": proposal.source_type}
    if proposal.channel is not None:
        params["channel"] = proposal.channel.value
    if proposal.template_id:
        params["template_id"] = proposal.template_id
    if scheduled is not None:
        params["scheduled_at"] = scheduled.isoformat()
    if proposal.purpose != "recovery":
        params["purpose"] = proposal.purpose

    decision = Decision(
        event_id=proposal.event_id, failure_class=mapping.failure_class,
        recoverability=mapping.recoverability,
        root_cause=(mapping.note or mapping.reason)[:200],
        action=proposal.action, params=params, expected_value_paise=0,
        p_recover=0.0, confidence=0.0, rationale="proposed by an external system",
        considered=(), decided_at=now,
    )
    known = proposal.customer
    # A nudge with no channel cannot be priced, and the consent and template rules will
    # already have nothing to check it against. Cost it at zero rather than raise.
    priceable = proposal.action is not ActionType.NUDGE or proposal.channel is not None
    state = EpisodeState(
        event_id=proposal.event_id,
        episode_started_at=_aware(proposal.episode_started_at),
        attempts_made=known.attempts_made,
        attempts_this_mandate_cycle=known.attempts_this_mandate_cycle,
        contacts_last_7d=known.contacts_last_7d,
        last_contact_at=_aware(known.last_contact_at),
        consented_channels=known.consented_channels,
        opted_out=known.opted_out, paid=known.paid, disputed=known.disputed,
        late_authorised=known.late_authorised,
        pre_debit_notice_sent_at=_aware(known.pre_debit_notice_sent_at),
        merchant_actions_today=known.merchant_actions_today,
        escalations_today=known.escalations_today,
        broken_promise_to_pay=known.broken_promise_to_pay,
        merchant_spend_today_paise=known.merchant_spend_today_paise,
        action_cost_paise=(direct_cost_paise(proposal.action, proposal.channel)
                           if priceable else 0),
        method=proposal.method,
        opted_out_at=_aware(known.opted_out_at),
        reserve_pay=(None if proposal.reserve_pay is None else ReservePay(
            remaining_paise=proposal.reserve_pay.remaining_paise,
            expires_at=_aware(proposal.reserve_pay.expires_at),
            revoked=proposal.reserve_pay.revoked)),
    )
    return evaluate(decision, state, now, policy)


def breaches_in(contacted: list[datetime], policy: dict | None = None
                ) -> list[tuple[str, ...]]:
    """For each contact, in time order, the contact rules it broke.

    Judged from the record alone, so only the rules a record can show: the contact
    window, the weekly cap, and the minimum gap. Consent and templates are not in it.
    """
    contact = (policy or load_policy())["contact"]
    quiet = contact["quiet_hours"]
    start, end = _hhmm(quiet["start"]), _hhmm(quiet["end"])
    tz = get_market(quiet.get("tz_market", "IN")).timezone
    cap = contact["max_per_customer_per_7d"]
    min_gap = timedelta(hours=contact["min_hours_between"])

    times = sorted(contacted)
    out: list[tuple[str, ...]] = []
    for i, at in enumerate(times):
        broken: list[str] = []
        if _in_quiet_hours(at, start, end, tz):
            broken.append("contact.quiet_hours")
        # Including this one: the cap is broken by the contact that exceeds it.
        if sum(1 for t in times[: i + 1] if t > at - CONTACT_WINDOW) > cap:
            broken.append("contact.max_per_customer_per_7d")
        if i > 0 and at - times[i - 1] < min_gap:
            broken.append("contact.min_hours_between")
        out.append(tuple(broken))
    return out


@dataclass
class PolicyCheckLog:
    """Every question, every answer, every confirmed contact. Insert-only, by trigger."""

    engine: Engine
    _locks: tuple[threading.Lock, ...] = field(
        default_factory=lambda: tuple(threading.Lock() for _ in range(LOCK_STRIPES)),
        repr=False)
    records: OperatorRecords = field(init=False, repr=False)

    def __post_init__(self) -> None:
        metadata.create_all(self.engine)
        for table in metadata.tables.values():
            if table.name != customer_locks.name:
                make_append_only(self.engine, table.name)
        make_append_only(self.engine, customer_locks.name)
        receipts.install(self.engine)
        self.records = OperatorRecords(self.engine, turn=self.turn)

    def checks_on_day_of(self, now: datetime) -> list[dict]:
        """Every check asked within a day either side of `now`, for the gate's daily counts.

        Filtered in Python because times are stored with their offsets; fine at pilot
        volume, and an index on a UTC column comes with the move off SQLite."""
        with self.engine.begin() as conn:
            rows = conn.execute(select(policy_checks.c.checked_at, policy_checks.c.allowed,
                                       policy_checks.c.action, policy_checks.c.request)
                                ).mappings().all()
        return [dict(r) for r in rows
                if abs(datetime.fromisoformat(r["checked_at"]) - now) <= timedelta(days=1)]

    @contextmanager
    def turn(self, customer_id: str) -> Iterator[None]:
        """Serialize a customer's whole check, including its receipt chain append."""
        if self.engine.dialect.name == "sqlite":
            with self._locks[zlib.crc32(customer_id.encode()) % len(self._locks)]:
                yield
            return
        if self.engine.dialect.name == "postgresql":
            stmt = pg_insert(customer_locks).values(customer_id=customer_id).on_conflict_do_nothing()
        elif self.engine.dialect.name == "mysql":
            stmt = mysql_insert(customer_locks).values(customer_id=customer_id).prefix_with("IGNORE")
        else:
            raise RuntimeError(f"customer locking is not supported for {self.engine.dialect.name}")
        # Make sure the lock row exists in its own short transaction first. Inserting and
        # locking in one transaction deadlocks on MySQL: concurrent INSERT IGNOREs on the
        # same new key take shared locks that the FOR UPDATE then cannot upgrade.
        with self.engine.begin() as conn:
            conn.execute(stmt)
        with self.engine.begin() as conn:
            conn.execute(select(customer_locks.c.customer_id)
                         .where(customer_locks.c.customer_id == customer_id)
                         .with_for_update()).first()
            yield

    # -- checks ---------------------------------------------------------------------

    def record(self, check_id: str, proposal: ProposedAction, verdict: PolicyVerdict,
               history: HistoryUsed, now: datetime, hold: Hold | None = None) -> None:
        """Write the check, and the slot it holds if it allowed a contact, together."""
        asked = {"check_id": check_id, "checked_at": now.isoformat(),
                 "event_id": proposal.event_id, "customer_id": proposal.customer_id,
                 "action": proposal.action.value, "allowed": int(verdict.allowed),
                 "blocked_rules": json.dumps([r.rule_id for r in verdict.rules_blocked]),
                 "request": proposal.model_dump_json(),
                 "history_used": history.model_dump_json()}
        with self.engine.begin() as conn:
            conn.execute(policy_checks.insert().values(**asked))
            receipts.append(conn, policy_checks, asked, proposal.customer_id, now)
            if hold is not None:
                held = {"check_id": check_id, "customer_id": proposal.customer_id,
                        "due_at": _stored(hold.due_at), "expires_at": _stored(hold.expires_at)}
                conn.execute(policy_holds.insert().values(**held))
                receipts.append(conn, policy_holds, held, proposal.customer_id, now)

    def all_check_owners(self) -> list[dict]:
        with self.engine.begin() as conn:
            return [dict(r) for r in conn.execute(
                select(policy_checks.c.check_id, policy_checks.c.customer_id)).mappings()]

    def for_customer(self, customer_id: str) -> list[dict]:
        with self.engine.begin() as conn:
            rows = conn.execute(
                select(policy_checks).where(policy_checks.c.customer_id == customer_id)
                .order_by(policy_checks.c.checked_at)).mappings().all()
        return [dict(r) for r in rows]

    # -- contacts -------------------------------------------------------------------

    def _contact_times(self, customer_id: str) -> list[datetime]:
        with self.engine.begin() as conn:
            rows = conn.execute(
                select(policy_contacts.c.contacted_at)
                .where(policy_contacts.c.customer_id == customer_id)).all()
        return sorted(datetime.fromisoformat(at) for (at,) in rows)

    def history(self, customer_id: str, now: datetime) -> tuple[int, datetime | None]:
        """(contacts in the 7 days to `now`, latest contact) from the record."""
        times = self._contact_times(customer_id)
        recent = sum(1 for t in times if now - CONTACT_WINDOW < t <= now + MAX_CLOCK_SKEW)
        # Stored in UTC for ordering; shown in the market's zone, like everything else.
        return recent, (times[-1].astimezone(get_market().timezone) if times else None)

    def holds(self, customer_id: str, now: datetime) -> list[Hold]:
        """Slots allowed for this customer that are neither confirmed nor lapsed."""
        confirmed = select(policy_contacts.c.check_id).where(
            policy_contacts.c.check_id.is_not(None))
        with self.engine.begin() as conn:
            rows = conn.execute(select(policy_holds).where(
                policy_holds.c.customer_id == customer_id,
                policy_holds.c.check_id.not_in(confirmed))).mappings().all()
            given_back = {check_id: datetime.fromisoformat(at) for check_id, at in conn.execute(
                select(policy_hold_releases.c.check_id, policy_hold_releases.c.released_at)
                .where(policy_hold_releases.c.check_id.in_([r["check_id"] for r in rows])))}
        tz = get_market().timezone
        held = (Hold(check_id=r["check_id"],
                     due_at=datetime.fromisoformat(r["due_at"]).astimezone(tz),
                     expires_at=datetime.fromisoformat(r["expires_at"]).astimezone(tz))
                for r in rows)
        # A release counts from its own time: a question asked before it saw the hold.
        return sorted((h for h in held if h.expires_at > now
                       and not (h.check_id in given_back and given_back[h.check_id] <= now)),
                      key=lambda h: h.due_at)

    def _release_row(self, check_id: str) -> dict | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(policy_hold_releases).where(
                policy_hold_releases.c.check_id == check_id)).mappings().first()
        return dict(row) if row else None

    def release(self, check_id: str, now: Now, reason: str | None = None
                ) -> HoldReleased:
        """Give a hold back. Raises HoldNotFound, or HoldNotReleasable if it holds nothing
        or its contact is already confirmed. Releasing twice, or after it lapsed, only says so."""
        row = self._check_row(check_id)
        if row is None:
            raise HoldNotFound(f"no check with id {check_id}")
        # Under the customer's turn, so a confirmation cannot land between the look and
        # the insert and leave a contact that has a release beside it.
        with self.turn(row["customer_id"]):
            return self._release(row, _read(now), reason)

    def _release(self, row: dict, now: datetime, reason: str | None) -> HoldReleased:
        check_id = row["check_id"]
        with self.engine.begin() as conn:
            expires = conn.execute(select(policy_holds.c.expires_at).where(
                policy_holds.c.check_id == check_id)).scalar()
            confirmed = conn.execute(select(policy_contacts.c.contact_id).where(
                policy_contacts.c.check_id == check_id)).first()
        if expires is None:
            why = ("was refused" if not row["allowed"]
                   else f"was for {row['action']}, which holds no contact slot")
            raise HoldNotReleasable(f"check {check_id} {why}, so it held no contact slot")
        if confirmed is not None:
            raise HoldNotReleasable(
                f"check {check_id} has been confirmed: that contact was made and stays "
                "in the record")
        earlier = self._release_row(check_id)
        if earlier is not None:
            return HoldReleased(check_id=check_id, status="already_released",
                                at=datetime.fromisoformat(earlier["released_at"]))
        lapsed = datetime.fromisoformat(expires)
        if lapsed <= now:
            return HoldReleased(check_id=check_id, status="already_lapsed", at=lapsed)
        released = {"check_id": check_id, "released_at": _stored(now), "reason": reason}
        with self.engine.begin() as conn:
            conn.execute(policy_hold_releases.insert().values(**released))
            receipts.append(conn, policy_hold_releases, released, row["customer_id"], now)
        return HoldReleased(check_id=check_id, status="released", at=now)

    def _check_row(self, check_id: str) -> dict | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(policy_checks).where(
                policy_checks.c.check_id == check_id)).mappings().first()
        return dict(row) if row else None

    def _contact_by_ref(self, contact_ref: str) -> dict | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(policy_contacts).where(
                policy_contacts.c.contact_ref == contact_ref)).mappings().first()
        return dict(row) if row else None

    def confirm(self, contact: ConfirmedContact, now: Now) -> ContactRecorded:
        """Record a contact that happened. Raises ContactRejected if it cannot be true."""
        with self.turn(contact.customer_id):
            return self._confirm(contact, _read(now))

    def _confirm(self, contact: ConfirmedContact, now: datetime) -> ContactRecorded:
        contacted_at = _aware(contact.contacted_at)
        if contacted_at > now + MAX_CLOCK_SKEW:
            raise ContactRejected(
                f"contacted_at {contacted_at.isoformat()} is in the future; confirm a "
                "contact after it is made, not when it is scheduled")

        if contact.contact_ref:
            earlier = self._contact_by_ref(contact.contact_ref)
            if earlier is not None:
                return self._repeat(earlier, contact, now)

        if contact.check_id:
            self._validate_check(contact)

        contact_id = uuid.uuid4().hex
        try:
            made = {"contact_id": contact_id, "customer_id": contact.customer_id,
                    "event_id": contact.event_id, "channel": contact.channel.value,
                    "contacted_at": _stored(contacted_at), "recorded_at": now.isoformat(),
                    "check_id": contact.check_id, "contact_ref": contact.contact_ref}
            with self.engine.begin() as conn:
                conn.execute(policy_contacts.insert().values(**made))
                receipts.append(conn, policy_contacts, made, contact.customer_id, now)
        except IntegrityError as exc:
            # Lost a race with a concurrent confirmation of the same check or ref.
            if contact.contact_ref and (earlier := self._contact_by_ref(contact.contact_ref)):
                return self._repeat(earlier, contact, now)
            raise ContactRejected(
                f"check {contact.check_id} has already been used for a contact") from exc

        recent, _ = self.history(contact.customer_id, now)
        return ContactRecorded(contact_id=contact_id, checked=bool(contact.check_id),
                               already_recorded=False, recorded_contacts_last_7d=recent)

    def _repeat(self, earlier: dict, contact: ConfirmedContact,
                now: datetime) -> ContactRecorded:
        """A confirmation sent twice. Same answer, counted once - unless it is not the
        same contact, in which case reusing the ref is an error, not a retry."""
        same = (earlier["customer_id"] == contact.customer_id
                and earlier["event_id"] == contact.event_id
                and earlier["channel"] == contact.channel.value)
        if not same:
            raise ContactRejected(
                f"contact_ref {contact.contact_ref!r} already identifies a different contact")
        recent, _ = self.history(contact.customer_id, now)
        return ContactRecorded(contact_id=earlier["contact_id"],
                               checked=bool(earlier["check_id"]), already_recorded=True,
                               recorded_contacts_last_7d=recent)

    def _validate_check(self, contact: ConfirmedContact) -> None:
        row = self._check_row(contact.check_id)
        if row is None:
            raise ContactRejected(f"no check with id {contact.check_id}")
        if row["customer_id"] != contact.customer_id:
            raise ContactRejected(f"check {contact.check_id} was for a different customer")
        if ActionType(row["action"]) not in CONTACT_ACTIONS:
            raise ContactRejected(
                f"check {contact.check_id} was for {row['action']}, which is not a contact")
        if not row["allowed"]:
            raise ContactRejected(
                f"check {contact.check_id} was refused ({row['blocked_rules']}). Record "
                "the contact without a check_id if it was made anyway; it will be "
                "flagged as unchecked")
        if self._release_row(contact.check_id) is not None:
            raise ContactRejected(
                f"check {contact.check_id} was released, so it no longer covers a contact"
                "; record it without a check_id and it will be flagged as unchecked")
        # Permission for the contact that was asked about, not for any later one. A
        # mismatch is still a contact and can still be recorded - without the check_id,
        # so the record shows it was not the one the gate approved.
        asked = ProposedAction.model_validate_json(row["request"])
        unchecked = "; record it without a check_id and it will be flagged as unchecked"
        if asked.event_id != contact.event_id:
            raise ContactRejected(
                f"check {contact.check_id} was for a different event{unchecked}")
        if asked.channel is not None and asked.channel != contact.channel:
            raise ContactRejected(
                f"check {contact.check_id} was for {asked.channel.value}, "
                f"not {contact.channel.value}{unchecked}")
        opens, closes = self._window(row)
        if not opens <= _aware(contact.contacted_at) <= closes:
            raise ContactRejected(
                f"check {contact.check_id} covered a contact from {opens.isoformat()} to "
                f"{closes.isoformat()}; {contact.contacted_at.isoformat()} is outside "
                f"the window{unchecked}")

    def _window(self, row: dict) -> tuple[datetime, datetime]:
        """When a contact may be made on an allowed check: from asking until the hold lapses."""
        with self.engine.begin() as conn:
            expires = conn.execute(select(policy_holds.c.expires_at).where(
                policy_holds.c.check_id == row["check_id"])).scalar()
        asked_at = datetime.fromisoformat(row["checked_at"])
        closes = datetime.fromisoformat(expires) if expires else asked_at + HOLD_FOR
        return asked_at - MAX_CLOCK_SKEW, closes + MAX_CLOCK_SKEW

    def contacts(self, customer_id: str, policy: dict | None = None) -> list[ContactEntry]:
        """Every contact recorded for one customer, each judged against the contract."""
        with self.engine.begin() as conn:
            rows = conn.execute(
                select(policy_contacts).where(policy_contacts.c.customer_id == customer_id)
                .order_by(policy_contacts.c.contacted_at)).mappings().all()
        return _judged([dict(r) for r in rows], policy)

    def all_contacts(self, policy: dict | None = None) -> list[tuple[str, ContactEntry]]:
        """(customer_id, entry) for every recorded contact, grouped by customer."""
        with self.engine.begin() as conn:
            rows = conn.execute(select(policy_contacts).order_by(
                policy_contacts.c.customer_id, policy_contacts.c.contacted_at)
            ).mappings().all()
        by_customer: dict[str, list[dict]] = {}
        for row in rows:
            by_customer.setdefault(row["customer_id"], []).append(dict(row))
        return [(customer, entry) for customer, group in by_customer.items()
                for entry in _judged(group, policy)]


def _judged(rows: list[dict], policy: dict | None) -> list[ContactEntry]:
    times = [datetime.fromisoformat(r["contacted_at"]) for r in rows]
    tz = get_market().timezone
    return [ContactEntry(
        contact_id=row["contact_id"], event_id=row["event_id"],
        channel=Channel(row["channel"]), contacted_at=at.astimezone(tz),
        check_id=row["check_id"], checked=bool(row["check_id"]), breaches=broken,
    ) for row, at, broken in zip(rows, times, breaches_in(times, policy), strict=True)]


def _history_used(proposal: ProposedAction, log: PolicyCheckLog | None,
                  now: datetime, holds: list[Hold]) -> HistoryUsed:
    known = proposal.customer
    caller_last = _aware(known.last_contact_at)
    if log is None:
        return HistoryUsed(caller_contacts_last_7d=known.contacts_last_7d,
                           recorded_contacts_last_7d=None,
                           contacts_last_7d=known.contacts_last_7d,
                           last_contact_at=caller_last, caller_under_reported=False)
    recorded, recorded_last = log.history(proposal.customer_id, now)
    held_last = holds[-1].due_at if holds else None
    latest = max((t for t in (caller_last, recorded_last, held_last) if t is not None),
                 default=None)
    return HistoryUsed(
        caller_contacts_last_7d=known.contacts_last_7d,
        recorded_contacts_last_7d=recorded,
        # The stricter of the two. A caller can make the answer more cautious, never less.
        # Holds are added to the record, not to the caller's figure: a sender that has
        # sent but not yet confirmed would count its own contact twice.
        contacts_last_7d=max(known.contacts_last_7d, recorded + len(holds)),
        last_contact_at=latest,
        caller_under_reported=(recorded > known.contacts_last_7d
                               or (recorded_last is not None
                                   and (caller_last is None or recorded_last > caller_last))),
        held_contacts=len(holds),
        held_until=max((h.expires_at for h in holds), default=None),
    )


def _given(proposal: ProposedAction, history: HistoryUsed) -> ProposedAction:
    """The proposal with the contact history the answer rests on in place of the caller's."""
    return proposal.model_copy(update={"customer": proposal.customer.model_copy(
        update={"contacts_last_7d": history.contacts_last_7d,
                "last_contact_at": history.last_contact_at})})


def _slot_held(holds: list[Hold]) -> BlockedRule:
    first, until = holds[0], max(h.expires_at for h in holds)
    return BlockedRule(
        rule_id=SLOT_HELD_RULE,
        reason=(f"Check {first.check_id} was allowed to contact this customer at "
                f"{first.due_at:%Y-%m-%d %H:%M} and has not confirmed it. The slot is held "
                f"until {until:%Y-%m-%d %H:%M}, or until that contact is confirmed or the "
                f"check is released."))


def _with_records(proposal: ProposedAction, log: PolicyCheckLog | None,
                  now: datetime) -> tuple[ProposedAction, RecordsUsed | None]:
    """The proposal with each record-covered fact replaced by the stricter of the record
    and the caller's report. With no record kept, the caller's report stands."""
    if log is None:
        return proposal, None
    known, records, who = proposal.customer, log.records, proposal.customer_id

    recorded_consent = records.consented_channels(who, now)
    consented = tuple(c for c in known.consented_channels if c in recorded_consent)
    recorded_out, recorded_out_at = records.opted_out(who, now)
    # An opt-out the caller reports without a time is of unknown age, the strictest
    # reading: an older record must not date it and so let it expire.
    out_at = (None if known.opted_out and known.opted_out_at is None else
              max((t for t in (_aware(known.opted_out_at), recorded_out_at) if t is not None),
                  default=None))
    on_event, on_sequence = records.attempts(who, proposal.event_id, proposal.mandate_id,
                                             proposal.sequence, now)
    caller_notice = _aware(known.pre_debit_notice_sent_at)
    recorded_notice = (records.last_notice(who, proposal.mandate_id, proposal.sequence, now)
                       if proposal.mandate_id else None)
    # A notice counts only if it is on record; a later claim by the caller only delays.
    notice = (None if recorded_notice is None
              else max(recorded_notice, caller_notice) if caller_notice else recorded_notice)
    actions, spend, escalations = gate_counts_today(log.checks_on_day_of(now), now)
    episode = records.episode_facts(who, proposal.event_id, now)

    looser = [name for name in episode.proven() if not getattr(known, name)]
    if set(known.consented_channels) - set(recorded_consent):
        looser.append("consented_channels")
    if recorded_out and not known.opted_out:
        looser.append("opted_out")
    if on_event > known.attempts_made:
        looser.append("attempts_made")
    if on_sequence is not None and on_sequence > known.attempts_this_mandate_cycle:
        looser.append("attempts_this_mandate_cycle")
    if caller_notice is not None and (recorded_notice is None or caller_notice < recorded_notice):
        looser.append("pre_debit_notice_sent_at")
    for name, gate in (("merchant_actions_today", actions),
                       ("merchant_spend_today_paise", spend),
                       ("escalations_today", escalations)):
        if gate > getattr(known, name):
            looser.append(name)

    used = RecordsUsed(
        consented_channels=recorded_consent, opted_out=recorded_out,
        opted_out_at=recorded_out_at, attempts_made=on_event,
        attempts_this_mandate_cycle=on_sequence, pre_debit_notice_sent_at=recorded_notice,
        paid=episode.paid, disputed=episode.disputed, late_authorised=episode.late_authorised,
        broken_promise_to_pay=episode.broken_promise_to_pay, gate_actions_today=actions, gate_spend_today_paise=spend,
        gate_escalations_today=escalations, caller_looser_on=tuple(looser))
    merged = known.model_copy(update={
        "consented_channels": consented,
        "opted_out": known.opted_out or recorded_out,
        "opted_out_at": out_at,
        "attempts_made": max(known.attempts_made, on_event),
        "attempts_this_mandate_cycle": max(known.attempts_this_mandate_cycle,
                                           on_sequence or 0),
        "pre_debit_notice_sent_at": notice,
        "merchant_actions_today": max(known.merchant_actions_today, actions),
        "merchant_spend_today_paise": max(known.merchant_spend_today_paise, spend),
        "escalations_today": max(known.escalations_today, escalations),
        **{name: True for name in episode.proven()},
    })
    return proposal.model_copy(update={"customer": merged}), used


def _verdict(proposal: ProposedAction, log: PolicyCheckLog | None, now: datetime,
             policy: dict | None) -> tuple[PolicyVerdict, HistoryUsed]:
    proposal, records = _with_records(proposal, log, now)
    holds = log.holds(proposal.customer_id, now) if log is not None else []
    history = _history_used(proposal, log, now, holds)
    if records is not None:
        history = history.model_copy(update={"records": records})
    verdict = verdict_for(_given(proposal, history), now, policy)
    if verdict.allowed or not holds:
        return verdict, history
    # Refused with holds counted. If the holds are the only reason, say that instead of
    # "last contact was 0.0h ago" about a contact that has not happened.
    unheld = _history_used(proposal, log, now, [])
    if verdict_for(_given(proposal, unheld), now, policy).allowed:
        verdict = verdict.model_copy(update={"rules_blocked": (_slot_held(holds),)})
    return verdict, history


def _hold(check_id: str, proposal: ProposedAction, verdict: PolicyVerdict,
          send_at: datetime | None, now: datetime) -> Hold | None:
    if not verdict.allowed or proposal.action not in CONTACT_ACTIONS:
        return None
    due = send_at or max(_aware(proposal.scheduled_at) or now, now)
    return Hold(check_id=check_id, due_at=due, expires_at=due + HOLD_FOR)


def check(proposal: ProposedAction, now: Now, log: PolicyCheckLog | None = None,
          policy: dict | None = None, unchecked: tuple[str, ...] = (),
          holdout: Holdout | None = None) -> CheckResult:
    """Answer, and write the answer down if there is somewhere to write it.

    The record is written BEFORE the answer is returned. A caller that is told "allowed"
    and then acts must never be able to hold an answer the log does not contain. With a
    log, an allowed contact also holds its slot, written in the same transaction.

    `unchecked` names rules whose facts nobody recorded (src/policy/unknowns.py). Passing
    them with nothing else wrong is not an allowance: the check is answered and recorded
    as refused by CANNOT_CHECK_RULE, holds no slot and offers no send time.

    With a `holdout`, the customer's arm is recorded, and a recovery action the contract
    allows for a held-out customer is refused by HOLDOUT_RULE instead (src/holdout.py).
    """
    if log is None:
        return _answer(proposal, _read(now), None, policy, unchecked, holdout)
    with log.turn(proposal.customer_id):
        return _answer(proposal, _read(now), log, policy, unchecked, holdout)


def _cannot_check(verdict: PolicyVerdict, unchecked: tuple[str, ...]) -> PolicyVerdict:
    reason = ("Not checked: " + ", ".join(unchecked)
              + " read facts nobody has recorded.")[:MAX_REASON_LENGTH]
    return verdict.model_copy(update={
        "allowed": False, "modified_params": None,
        "rules_blocked": (BlockedRule(rule_id=CANNOT_CHECK_RULE, reason=reason),)})


def _held_out(verdict: PolicyVerdict) -> PolicyVerdict:
    return verdict.model_copy(update={
        "allowed": False, "modified_params": None, "required_action": None,
        "rules_blocked": (BlockedRule(rule_id=HOLDOUT_RULE, reason=HOLDOUT_REASON),)})


def _answer(proposal: ProposedAction, now: datetime, log: PolicyCheckLog | None,
            policy: dict | None, unchecked: tuple[str, ...] = (),
            holdout: Holdout | None = None) -> CheckResult:
    verdict, history = _verdict(proposal, log, now, policy)
    # A refusal that rests only on rules whose facts nobody recorded is no finding either:
    # record what the caller is told, "cannot check", not a breach nobody established.
    if unchecked and not [b for b in verdict.rules_blocked if b.rule_id not in unchecked]:
        verdict = _cannot_check(verdict, unchecked)
    if holdout is not None:
        arm = holdout.used(proposal.customer_id)
        history = history.model_copy(update={"holdout": arm})
        # Only an allowance becomes "held out": a refusal stays the contract's refusal,
        # and a consent request or NO_ACTION is never held back.
        if (verdict.allowed and holds_back(arm)
                and is_recovery(proposal.purpose, proposal.action.value)):
            verdict = _held_out(verdict)
    # A new send time is only offered for an action that may be sent at all. Returning
    # one beside "blocked" reads as "try again at nine", which is not what was decided.
    shifted = (verdict.modified_params or {}).get("scheduled_at") if verdict.allowed else None
    if isinstance(shifted, str):
        shifted = datetime.fromisoformat(shifted)

    check_id = uuid.uuid4().hex
    if log is not None:
        log.record(check_id, proposal, verdict, history, now,
                   _hold(check_id, proposal, verdict, shifted, now))
    return CheckResult(
        check_id=check_id, checked_at=now, allowed=verdict.allowed,
        blocked_by=verdict.rules_blocked, send_at=shifted,
        required_action=verdict.required_action,
        rules_evaluated=len(verdict.rules_evaluated), logged=log is not None,
        history=history,
    )


EXPORT_COLUMNS = ("customer_id", "contact_id", "event_id", "channel", "contacted_at",
                  "checked", "check_id", "breaches")


def export_contacts(log: PolicyCheckLog, out: Path) -> tuple[int, int, int]:
    """Write every recorded contact to CSV. Returns (contacts, unchecked, with a breach)."""
    entries = log.all_contacts()
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(EXPORT_COLUMNS)
        for customer_id, e in entries:
            writer.writerow((customer_id, e.contact_id, e.event_id, e.channel.value,
                             e.contacted_at.isoformat(), "yes" if e.checked else "no",
                             e.check_id or "", ";".join(e.breaches)))
    return (len(entries), sum(1 for _, e in entries if not e.checked),
            sum(1 for _, e in entries if e.breaches))


def main() -> None:
    ap = argparse.ArgumentParser(description="Export the recorded contact history")
    ap.add_argument("--db", required=True, help="SQLAlchemy URL of the policy-check database")
    ap.add_argument("--out", required=True, help="CSV file to write")
    args = ap.parse_args()
    out = Path(args.out)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        total, unchecked, breached = export_contacts(
            PolicyCheckLog(create_engine(args.db, future=True)), out)
    except OSError as exc:
        sys.exit(f"could not write {out}: {exc}")
    print(f"{total:,} contacts -> {out}  ({unchecked:,} made without an allowed check, "
          f"{breached:,} breaking a contact rule)")


if __name__ == "__main__":
    main()


def receipted_tables() -> tuple[Table, ...]:
    """Every table whose rows carry a receipt (src/ledger/receipts.py).

    Not customer_locks: its rows are lock handles for PostgreSQL and MySQL, written
    outside the record's transactions, and say nothing about any check.
    """
    from .records import metadata as record_metadata

    return (*(t for t in metadata.tables.values() if t.name != customer_locks.name),
            *record_metadata.tables.values())


def policy_receipt_owner(engine: Engine, table_name: str, row: dict) -> str:
    """Return a policy receipt's customer owner under the contract log rules."""
    if table_name == "policy_hold_releases":
        with engine.connect() as conn:
            return conn.execute(select(policy_checks.c.customer_id).where(
                policy_checks.c.check_id == row["check_id"]
            )).scalar_one_or_none() or ""
    return row["customer_id"]


def verify_receipts(log: PolicyCheckLog, trusted_public_key: str | None = None):
    """Check every receipt, chain and signed root in a contract-check database."""
    def owner(table_name: str, row: dict) -> str:
        return policy_receipt_owner(log.engine, table_name, row)

    return receipts.verify(log.engine, receipted_tables(), owner, trusted_public_key)
