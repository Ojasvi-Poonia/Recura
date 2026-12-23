"""Shadow mode — decide on live traffic, send nothing, and see what comes back anyway.

A merchant will not let an untested system contact customers, and should not. Shadow mode
is the step before that. Point a webhook at Recura and for every failed payment it runs
the same decide and govern steps as the batch, writes the decision to the append-only
ledger, and stops there. No retry is attempted and no message is composed.

It also answers a question most merchants cannot answer today. Because nothing is sent,
every payment that arrives after a failure arrived under the merchant's EXISTING process.
That is the baseline any later recovery claim has to beat, measured on their own traffic
before a single customer has been treated.

    make serve SHADOW=1          receive webhooks, decide, log
    make shadow-report           what was seen, what would have been done, what came back

HOW A FAILURE IS JOINED TO THE PAYMENT THAT SETTLES IT
The retry that succeeds is a different payment from the one that failed. What they share
is the order, invoice or subscription they belong to, so every id on a payload is kept as
a correlation key. A stop counts for an episode only when it shares a key AND happened at
or after the failure - by the payload's own timestamps, never by arrival order, because
Razorpay does not guarantee delivery order. The time test is what stops last month's
`subscription.charged` from settling this month's halted subscription.

Everything here is insert-only. Closing an episode is a join, not an update.

AN A/A TEST ON REAL TRAFFIC
Each failure is also assigned the arm a live test would put its customer in
(src/assignment.py), and the assignment is stored with the decision. In shadow mode
neither arm is treated, so the two must recover at the same rate. The summary reports
the difference with a bootstrap interval. If that interval excludes zero the split is
broken, and it is far better to learn that now than after a pilot has reported lift.

AN EPISODE RUNS ITS COURSE
Each decision schedules the next look, on the loop's own spacing: thirty hours after a
refusal or a block, six after an action lands. `tick()` decides whatever has come due,
through the same preview with the episode so far, and stops scheduling once money has
arrived on one of the episode's keys, the contract's horizon has passed, or the episode
has had as many decisions as the loop allows. A follow-up is a ledger entry whose id is
fixed by the event and its sequence, so two processes ticking at once decide it once.
Run ONE ticking process, though: the server's own tick or cron, not both. Each process
holds its own copy of the contacts and budgets earlier decisions booked, so a second one
decides against a stale copy. A lock in the database comes with the move off SQLite.

    make shadow-tick             decide the follow-ups that are due, once (for cron)
    RECURA_SHADOW_TICK_SECONDS   or have `make serve` tick by itself

WHAT IT DOES NOT DO
It does not learn: a decision that was never executed has no outcome to learn from. And
the recovery it reports is right-censored - an episode opened an hour ago has not had its
three weeks - so the summary gives the open count beside the rate rather than a rate alone.
"""

from __future__ import annotations

import argparse
import json
import threading
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

import numpy as np
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    create_engine,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from .agent import MAX_DECISIONS, RETRY_ACTIONS, Agent
from .assignment import (
    HOLDOUT,
    HOLDOUT_FRACTION,
    PUBLIC_DEFAULT,
    TREATMENT,
    AssignmentSalt,
    assign_arm,
    salt_from_env,
)
from .clock import Clock, SystemClock
from .ingest.audit_report import BLOCKED_LABEL, Bucket, buckets
from .ingest.webhook import SUCCESS_EVENTS
from .ledger import receipts as hash_receipts
from .ledger.store import Ledger, ledger_entries, make_append_only, make_entry
from .market import get_market
from .models import (
    ActionResult,
    ActionType,
    BlockedRule,
    Decision,
    PolicyVerdict,
    Recoverability,
    RiskEvent,
)
from .policy.engine import is_blocked, load_policy

SHADOW_ARM = "shadow"
DEFAULT_DB_URL = "sqlite:///recura_shadow.db"
MONEY_ARRIVED = frozenset(SUCCESS_EVENTS.values())

# Below this many customers in either arm an interval is too wide to mean anything, and
# printing one invites reading it anyway.
MIN_CUSTOMERS_PER_ARM = 30
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 20261116

metadata = MetaData()

episode_keys = Table(
    "shadow_episode_keys", metadata,
    Column("correlation_key", String(64), primary_key=True),
    Column("event_id", String(64), primary_key=True),
)

stops = Table(
    "shadow_stops", metadata,
    Column("correlation_key", String(64), primary_key=True),
    Column("stop_reason", String(40), primary_key=True),
    Column("occurred_at", String(40), primary_key=True),
)

assignments = Table(
    "shadow_assignments", metadata,
    Column("event_id", String(64), primary_key=True),
    Column("customer_id", String(128), nullable=False),
    Column("arm", String(16), nullable=False),
    # Which salt made the split (src/assignment.py), never the salt itself. NULL only on
    # rows written before versions were recorded; those are left as they were.
    Column("salt_version", String(64), nullable=True),
)

# The next look at an episode. Done once the ledger holds an entry at that sequence;
# never updated or deleted. `due_at` is UTC ISO with microseconds, so it sorts as text.
follow_ups = Table(
    "shadow_follow_ups", metadata,
    Column("event_id", String(64), primary_key=True),
    Column("sequence", Integer, primary_key=True),
    Column("due_at", String(40), nullable=False),
)

receipts = Table(
    "webhook_receipts", metadata,
    Column("receipt_id", String(128), primary_key=True),
    Column("received_at", String(40), nullable=False),
)


@dataclass(frozen=True)
class ArmBaseline:
    """One arm of the split a live test would use. Untreated here, like the other."""

    arm: str
    customers: int
    episodes: int
    paid_unaided: int


@dataclass(frozen=True)
class AACheck:
    """Treatment minus holdout, in percentage points, with neither arm treated."""

    difference_pp: float
    ci_low_pp: float
    ci_high_pp: float
    consistent_with_zero: bool


@dataclass(frozen=True)
class ShadowSummary:
    """What shadow mode has seen. Amounts are minor units of `currency`."""

    currency: str
    episodes: int
    at_risk_minor: int
    # Paid with nothing sent: the merchant's baseline under their existing process.
    paid_unaided: int
    paid_unaided_minor: int
    ended_unpaid: int          # cancelled or disputed
    still_open: int            # no outcome yet - why the rate below is a floor
    actions: tuple[Bucket, ...]
    blocked_rules: tuple[Bucket, ...]
    merchant_bugs: tuple[Bucket, ...]
    stop_reasons: tuple[tuple[str, int], ...]
    executed: int = 0          # always 0; reported so the claim is checkable
    follow_ups_decided: int = 0   # later looks at an episode, after the first decision
    follow_ups_scheduled: int = 0  # looks still to come on episodes that are still open
    arms: tuple[ArmBaseline, ...] = ()
    aa_check: AACheck | None = None   # None until both arms have enough customers


@dataclass(frozen=True)
class ShadowCandidate:
    action: ActionType
    expected_value_minor: int


@dataclass(frozen=True)
class ShadowDecision:
    sequence: int
    decided_at: datetime
    action: ActionType
    allowed: bool
    rules_blocked: tuple[BlockedRule, ...]
    rationale: str
    expected_value_minor: int
    considered: tuple[ShadowCandidate, ...]
    executed: bool

    @classmethod
    def from_row(cls, row: dict) -> ShadowDecision:
        decision = Decision.model_validate_json(row["decision"])
        verdict = PolicyVerdict.model_validate_json(row["policy_verdict"])
        result = ActionResult.model_validate_json(row["action_result"])
        return cls(
            sequence=row["sequence_number"],
            decided_at=datetime.fromisoformat(row["clock_time"]),
            action=decision.action,
            allowed=verdict.allowed,
            rules_blocked=verdict.rules_blocked,
            rationale=decision.rationale,
            expected_value_minor=decision.expected_value_paise,
            considered=tuple(ShadowCandidate(c.action, c.expected_value_paise)
                             for c in decision.considered),
            executed=result.executed,
        )


@dataclass(frozen=True)
class ShadowOutcome:
    reason: str
    occurred_at: datetime


@dataclass(frozen=True)
class ShadowEpisode:
    """One opening failure and its history. Amounts are minor units of `currency`."""

    event_id: str
    customer_id: str
    amount_minor: int
    currency: str
    reason: str | None
    method: str | None
    opened_at: datetime
    arm: str | None
    decisions: tuple[ShadowDecision, ...]
    outcome: ShadowOutcome | None
    next_look_at: datetime | None


@dataclass
class ShadowRecorder:
    """Decides, logs, and executes nothing. One instance per process."""

    ledger: Ledger
    clock: Clock = field(default_factory=SystemClock)
    agent: Agent = field(default_factory=Agent.for_preview)
    holdout_fraction: float = HOLDOUT_FRACTION
    # A bare string is taken as a salt with no stated version, and gets a fingerprint.
    assignment_salt: AssignmentSalt | str = PUBLIC_DEFAULT
    # The agent and the sequence counter are not safe to interleave, and webhooks are
    # handled on a thread pool.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.assignment_salt, str):
            self.assignment_salt = AssignmentSalt.of(self.assignment_salt)
        metadata.create_all(self.ledger.engine)
        hash_receipts.install(self.ledger.engine)
        _add_salt_version_column(self.ledger.engine)
        _refuse_a_second_salt(self.ledger.engine, self.assignment_salt)
        for table in metadata.tables:
            make_append_only(self.ledger.engine, table)
        self._replay_bookings()
        self._schedule_unscheduled()

    def _arm_for(self, conn, customer_id: str) -> dict:
        """The customer's stored arm if they have one, else a fresh one from the salt.

        Assignment is by customer, and a stored arm is never rewritten. The salt cannot
        change under a database (`_refuse_a_second_salt`), but the holdout fraction can,
        and recomputing would then move a customer already assigned.
        """
        stored = conn.execute(
            select(assignments.c.arm, assignments.c.salt_version)
            .where(assignments.c.customer_id == customer_id)
            .order_by(assignments.c.event_id).limit(1)).first()
        if stored is not None:
            return {"arm": stored.arm, "salt_version": stored.salt_version}
        return {"arm": assign_arm(customer_id, self.holdout_fraction,
                                  self.assignment_salt.value),
                "salt_version": self.assignment_salt.version}

    def _schedule_unscheduled(self) -> None:
        """Give an open episode its next look if it has none.

        Episodes decided before follow-ups existed have no schedule row, and without
        this they would never be looked at again.
        """
        with self.ledger.engine.begin() as conn:
            rows = conn.execute(
                select(ledger_entries).where(ledger_entries.c.arm == SHADOW_ARM)
                .order_by(ledger_entries.c.event_id, ledger_entries.c.sequence_number)
            ).mappings().all()
            episodes: dict[str, list] = {}
            for row in rows:
                episodes.setdefault(row["event_id"], []).append(row)
            for entries in episodes.values():
                last = entries[-1]
                self._schedule(conn, _opening(entries), len(entries),
                               self.agent.next_look(
                                   Decision.model_validate_json(last["decision"]),
                                   PolicyVerdict.model_validate_json(last["policy_verdict"]),
                                   datetime.fromisoformat(last["clock_time"])))

    def _replay_bookings(self) -> None:
        """Rebuild the contacts and budgets earlier decisions booked, after a restart.

        The agent keeps them in memory. Without this a restarted server would judge the
        next failure as if no earlier one had been decided.
        """
        with self.ledger.engine.begin() as conn:
            rows = conn.execute(
                select(ledger_entries.c.observed_state, ledger_entries.c.decision,
                       ledger_entries.c.policy_verdict, ledger_entries.c.clock_time)
                .where(ledger_entries.c.arm == SHADOW_ARM)
                .order_by(ledger_entries.c.clock_time, ledger_entries.c.entry_id)).all()
        for state, decision, verdict, at in rows:
            self.agent.book(RiskEvent.model_validate_json(state),
                            Decision.model_validate_json(decision),
                            PolicyVerdict.model_validate_json(verdict),
                            datetime.fromisoformat(at))

    # -- idempotency, same interface as ingest.webhook.IdempotencyStore -----------

    def is_duplicate(self, receipt_id: str | None) -> bool:
        if not receipt_id:
            return False
        with self.ledger.engine.begin() as conn:
            return conn.execute(select(receipts.c.receipt_id).where(
                receipts.c.receipt_id == receipt_id)).first() is not None

    def remember(self, receipt_id: str | None) -> None:
        if receipt_id:
            self._insert(receipts, receipt_id=receipt_id,
                         received_at=self.clock.now().isoformat())

    # -- the two things a webhook can mean ----------------------------------------

    def record(self, event: RiskEvent, keys: tuple[str, ...] = (),
               receipt_id: str | None = None) -> tuple[Decision, PolicyVerdict] | None:
        """Decide on one failure and write the decision down. Nothing is executed.

        With a receipt id, the receipt and the decision are written in one transaction,
        and None is returned if that receipt is already there. Checking first and
        remembering afterwards let a redelivery that arrived while the first delivery
        was in flight, or after a crash between the two writes, record a second
        decision for the same failure.
        """
        now = self.clock.now()
        with self._lock:
            try:
                with self.ledger.engine.begin() as conn:
                    if receipt_id:
                        self._insert_row(conn, receipts, {
                            "receipt_id": receipt_id, "received_at": now.isoformat()})
                    entries = _entries(conn, event.event_id)
                    # Keys and arm in the same transaction as the decision: an episode
                    # that can be ticked must also be joinable to the payment ending it.
                    # Stored now, before any outcome can be known. A second decision for
                    # the same failure keeps the first assignment, and a customer seen
                    # before keeps their first arm.
                    _insert_missing(conn, assignments, [{
                        "event_id": event.event_id, "customer_id": event.customer_id,
                        **self._arm_for(conn, event.customer_id)}], now)
                    _insert_missing(conn, episode_keys, [
                        {"correlation_key": key, "event_id": event.event_id}
                        for key in dict.fromkeys((event.event_id, *keys))], now)
                    if len(entries) >= MAX_DECISIONS:
                        # The episode has had every decision the loop allows; a further
                        # failure on it is recorded as seen, not decided again.
                        last = entries[-1]
                        return (Decision.model_validate_json(last["decision"]),
                                PolicyVerdict.model_validate_json(last["policy_verdict"]))
                    started = _opening(entries).observed_at if entries else event.observed_at
                    decision, verdict = self._decide(event, entries, started, now)
                    self._write(conn, event, len(entries), decision, verdict, now)
            except IntegrityError:
                if receipt_id and self.is_duplicate(receipt_id):
                    return None
                raise
            # Booked only once the decision is on disk, so the two cannot disagree.
            self.agent.book(event, decision, verdict, now)
        return decision, verdict

    def tick(self) -> int:
        """Decide every follow-up that has come due. Returns how many were decided."""
        now = self.clock.now()
        with self.ledger.engine.begin() as conn:
            due = conn.execute(_undecided().where(follow_ups.c.due_at <= _utc(now))
                               .order_by(follow_ups.c.due_at, follow_ups.c.event_id,
                                         follow_ups.c.sequence)).all()
        decided = 0
        for event_id, sequence in due:
            with self._lock:
                decided += self._follow_up(event_id, sequence, now)
        return decided

    def pending(self) -> int:
        """Follow-ups not yet decided on episodes that are still open."""
        now = self.clock.now()
        with self.ledger.engine.begin() as conn:
            rows = conn.execute(_undecided()).all()
            made = dict(conn.execute(
                select(ledger_entries.c.event_id, func.count())
                .where(ledger_entries.c.arm == SHADOW_ARM)
                .group_by(ledger_entries.c.event_id)).all())
            opening = dict(conn.execute(
                select(ledger_entries.c.event_id, ledger_entries.c.observed_state)
                .where(ledger_entries.c.arm == SHADOW_ARM,
                       ledger_entries.c.sequence_number == 0)).all())
            ended = _stop_times(conn)
        count = 0
        for event_id, sequence in rows:
            if made.get(event_id) != sequence or event_id not in opening:
                continue
            event = RiskEvent.model_validate_json(opening[event_id])
            if not self._closed(event, sequence, now, ended.get(event_id, ())):
                count += 1
        return count

    def _follow_up(self, event_id: str, sequence: int, now: datetime) -> bool:
        """Decide one due follow-up, unless it is done or its episode has ended.

        The stop check, the decision and the write share one transaction, so a payment
        committed while the follow-up is being decided either closes it or lands after.
        """
        try:
            with self.ledger.engine.begin() as conn:
                entries = _entries(conn, event_id)
                if len(entries) != sequence:
                    return False   # already decided, here or by another process
                event = _opening(entries)
                ended = _stop_times(conn, event_id).get(event_id, ())
                if self._closed(event, sequence, now, ended):
                    return False
                decision, verdict = self._decide(event, entries, event.observed_at, now)
                self._write(conn, event, sequence, decision, verdict, now)
        except (IntegrityError, OperationalError):
            return False   # another process decided it, or holds the lock; next tick
        self.agent.book(event, decision, verdict, now)
        return True

    def _decide(self, event: RiskEvent, entries: list[dict], started: datetime,
                now: datetime) -> tuple[Decision, PolicyVerdict]:
        """The next decision, given the episode so far, as the loop would make it."""
        so_far = [(Decision.model_validate_json(e["decision"]),
                   PolicyVerdict.model_validate_json(e["policy_verdict"])) for e in entries]
        notices = [Agent._scheduled_at(d, v, datetime.fromisoformat(e["clock_time"]))
                   for (d, v), e in zip(so_far, entries, strict=True)
                   if v.allowed and d.action is ActionType.NUDGE]
        return self.agent.preview(
            event, now, started=started,
            attempts=sum(1 for d, v in so_far if v.allowed and d.action in RETRY_ACTIONS),
            refused=frozenset(d.action for d, v in so_far if is_blocked(d, v)),
            seq=len(entries),
            pre_debit_notice_at=max(notices) if event.source_type == "mandate" and notices
            else None)

    def _write(self, conn, event: RiskEvent, sequence: int, decision: Decision,
               verdict: PolicyVerdict, now: datetime) -> None:
        """One decision into the ledger, and its next look, in the caller's transaction."""
        self.ledger.append(make_entry(
            entry_id=uuid.uuid5(uuid.NAMESPACE_OID,
                                f"{SHADOW_ARM}:{event.event_id}:{sequence}").hex,
            event_id=event.event_id, arm=SHADOW_ARM, sequence_number=sequence,
            observed_state=event, decision=decision, policy_verdict=verdict,
            action_result=ActionResult(executed=False, action=decision.action),
            clock_time=now,
        ), conn)
        entry = conn.execute(select(ledger_entries).where(
            ledger_entries.c.entry_id == uuid.uuid5(
                uuid.NAMESPACE_OID, f"{SHADOW_ARM}:{event.event_id}:{sequence}").hex
        )).mappings().one()
        row = dict(entry)
        hash_receipts.append(conn, ledger_entries, row,
                             chain_owner(ledger_entries.name, row), now)
        self._schedule(conn, event, sequence + 1, self.agent.next_look(decision, verdict, now))

    def _schedule(self, conn, event: RiskEvent, sequence: int, due: datetime) -> None:
        """Schedule the look at `sequence`, unless there is none to take or it exists."""
        # A look past the horizon is never taken: the loop's next pass closes the episode.
        if sequence >= MAX_DECISIONS or _past_horizon(event, due, self.agent.policy):
            return
        _insert_missing(conn, follow_ups, [{
            "event_id": event.event_id, "sequence": sequence, "due_at": _utc(due)}], due)

    def _closed(self, event: RiskEvent, sequence: int, now: datetime,
                stopped_at: Iterable[datetime]) -> bool:
        return _closed(event, sequence, now, stopped_at, self.agent.policy)

    def stop(self, keys: tuple[str, ...], reason: str,
             occurred_at: datetime | None = None) -> None:
        """Record that money arrived, or that an episode ended some other way.

        Recorded whether or not a failure with these keys has been seen. Most stops
        belong to payments that never failed, but the failure this one settles may
        simply not have been delivered yet.
        """
        at = (occurred_at or self.clock.now()).isoformat()
        self._insert_new(stops, [{"correlation_key": key, "stop_reason": reason,
                                  "occurred_at": at} for key in keys])

    def _insert(self, table: Table, **row: str) -> None:
        try:
            with self.ledger.engine.begin() as conn:
                self._insert_row(conn, table, row)
        except IntegrityError:
            pass   # a redelivery of something already recorded; the first row stands

    def _insert_new(self, table: Table, rows: list[dict[str, str]]) -> None:
        """Insert the rows that are not already there, in one transaction.

        One commit per webhook rather than one per row. If another process inserts the
        same row between the check and the write, fall back to row-at-a-time, where a
        collision costs only that row.
        """
        key_columns = [c.name for c in table.primary_key.columns]
        try:
            with self.ledger.engine.begin() as conn:
                for row in rows:
                    present = conn.execute(select(table).where(
                        *(table.c[name] == row[name] for name in key_columns))).first()
                    if present is None:
                        self._insert_row(conn, table, row)
        except IntegrityError:
            for row in rows:
                self._insert(table, **row)

    def _insert_row(self, conn, table: Table, row: dict) -> None:
        conn.execute(table.insert().values(**row))
        hash_receipts.append(conn, table, row, chain_owner(table.name, row), self.clock.now())

    # -- reading it back ----------------------------------------------------------

    def episode(self, event_id: str) -> ShadowEpisode | None:
        return read_episode(self.ledger.engine, event_id, self.clock, self.agent.policy)

    def summary(self) -> ShadowSummary:
        with self.ledger.engine.begin() as conn:
            entries = conn.execute(
                select(ledger_entries).where(ledger_entries.c.arm == SHADOW_ARM)
                .order_by(ledger_entries.c.event_id, ledger_entries.c.sequence_number)
            ).mappings().all()
            assigned = {event_id: (customer_id, arm) for event_id, customer_id, arm
                        in conn.execute(select(assignments.c.event_id,
                                               assignments.c.customer_id,
                                               assignments.c.arm)).all()}
            # One episode per event id; the latest decision is used for the summary.
            latest = {row["event_id"]: row for row in entries}
            episodes = [_Episode.from_row(row) for row in latest.values()]
            opened = {e.event_id: e.opened_at for e in episodes}
            outcomes = {event_id: stop.reason for event_id, stop
                        in _outcomes(opened, conn.execute(_stop_query())).items()}
        follow_ups_decided = sum(1 for row in entries if row["sequence_number"] > 0)

        paid = [e for e in episodes if outcomes.get(e.event_id) in MONEY_ARRIVED]
        ended_unpaid = [e for e in episodes
                        if e.event_id in outcomes and outcomes[e.event_id] not in MONEY_ARRIVED]
        per_customer = _per_customer(episodes, {e.event_id for e in paid}, assigned)
        return ShadowSummary(
            currency=get_market().currency.code,
            episodes=len(episodes),
            at_risk_minor=sum(e.amount for e in episodes),
            paid_unaided=len(paid),
            paid_unaided_minor=sum(e.amount for e in paid),
            ended_unpaid=len(ended_unpaid),
            still_open=len(episodes) - len(paid) - len(ended_unpaid),
            actions=buckets((e.action_label, e.amount) for e in episodes),
            blocked_rules=buckets((e.blocked_by, e.amount) for e in episodes if e.blocked_by),
            merchant_bugs=buckets((e.reason or "unspecified", e.amount)
                                  for e in episodes if e.merchant_bug),
            stop_reasons=tuple(sorted(Counter(outcomes.values()).items())),
            executed=sum(1 for e in episodes if e.executed),
            follow_ups_decided=follow_ups_decided,
            follow_ups_scheduled=self.pending(),
            arms=tuple(ArmBaseline(arm, len(rows), sum(n for _, n in rows),
                                   sum(p for p, _ in rows))
                       for arm, rows in per_customer.items()),
            aa_check=_aa_check(per_customer),
        )


def read_episode(engine: Engine, event_id: str, clock: Clock,
                 policy: dict | None = None) -> ShadowEpisode | None:
    """Read an episode without initializing a recorder or backfilling its schedule."""
    database = engine.url.database
    if engine.dialect.name == "sqlite" and database:
        if engine.url.query.get("uri") == "true" and database.startswith("file:"):
            database = unquote(urlsplit(database).path)
        if (database != ":memory:" and engine.url.query.get("mode") != "memory"
                and not Path(database).exists()):
            return None   # opening a missing SQLite file would create it

    now = clock.now()
    with engine.connect() as conn:
        # sqlite3's default transaction mode does not start a snapshot for SELECTs.
        if (conn.dialect.name == "sqlite"
                and not conn.connection.driver_connection.in_transaction):
            conn.exec_driver_sql("BEGIN")
        tables = set(inspect(conn).get_table_names())
        if ledger_entries.name not in tables or not (entries := _entries(conn, event_id)):
            return None
        event = _opening(entries)
        arm = None
        if assignments.name in tables:
            arm = conn.execute(select(assignments.c.arm).where(
                assignments.c.event_id == event_id)).scalar_one_or_none()
        outcome = None
        if {episode_keys.name, stops.name} <= tables:
            outcome = _outcomes({event_id: event.observed_at},
                                conn.execute(_stop_query(event_id))).get(event_id)
            if outcome and outcome.occurred_at > now:
                outcome = None   # not yet happened, as far as this clock knows; _closed agrees
        next_look_at = None
        if follow_ups.name in tables:
            due = conn.execute(_undecided().with_only_columns(follow_ups.c.due_at)
                               .where(follow_ups.c.event_id == event_id,
                                      follow_ups.c.sequence == len(entries))).scalar_one_or_none()
            stopped_at = (outcome.occurred_at,) if outcome else ()
            if due is not None and not _closed(event, len(entries), now, stopped_at, policy):
                next_look_at = datetime.fromisoformat(due).astimezone(event.observed_at.tzinfo)

    return ShadowEpisode(
        event_id=event_id,
        customer_id=event.customer_id,
        amount_minor=event.amount_paise,
        currency=event.currency,
        reason=event.razorpay_error.reason if event.razorpay_error else None,
        method=event.method,
        opened_at=event.observed_at,
        arm=arm,
        decisions=tuple(ShadowDecision.from_row(row) for row in entries),
        outcome=outcome,
        next_look_at=next_look_at,
    )


def _past_horizon(event: RiskEvent, when: datetime, policy: dict | None) -> bool:
    # Whole days, as the contract's own episode.max_days rule counts them, so shadow
    # mode stops looking exactly when the loop would.
    policy = policy if policy is not None else load_policy()
    return (when - event.observed_at).days > policy["episode"]["max_days"]


def _closed(event: RiskEvent, sequence: int, now: datetime, stopped_at: Iterable[datetime],
            policy: dict | None) -> bool:
    """Has this episode ended: decisions used up, horizon passed, or a stop on one
    of its keys between the failure and now? A stop stamped in the future (a skewed
    clock upstream) does not end an episode before it happens."""
    return (sequence >= MAX_DECISIONS or _past_horizon(event, now, policy)
            or any(event.observed_at <= at <= now for at in stopped_at))


def _utc(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def _entries(conn, event_id: str) -> list[dict]:
    """One episode's shadow decisions, in order."""
    return [dict(r) for r in conn.execute(
        select(ledger_entries).where(ledger_entries.c.event_id == event_id,
                                     ledger_entries.c.arm == SHADOW_ARM)
        .order_by(ledger_entries.c.sequence_number)).mappings()]


def _undecided():
    """Follow-ups with no shadow decision at their sequence yet."""
    decided = ledger_entries.alias("decided")
    return (select(follow_ups.c.event_id, follow_ups.c.sequence)
            .select_from(follow_ups.outerjoin(decided, and_(
                decided.c.event_id == follow_ups.c.event_id,
                decided.c.sequence_number == follow_ups.c.sequence,
                decided.c.arm == SHADOW_ARM)))
            .where(decided.c.entry_id.is_(None)))


def _add_salt_version_column(engine: Engine) -> None:
    """Give a shadow database made before salt versions existed its salt_version column.

    `create_all` does not add a column to a table that is already there. Adding one is
    not an UPDATE, so the append-only triggers allow it, and the rows already stored
    keep NULL: what salt made them is not known, so it is not written in afterwards.
    """
    def has_column() -> bool:
        with engine.connect() as conn:
            return "salt_version" in {c["name"] for c
                                      in inspect(conn).get_columns(assignments.name)}

    if has_column():
        return
    try:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {assignments.name} "
                              "ADD COLUMN salt_version VARCHAR(64)"))
    except DBAPIError:
        # Another process starting at the same moment (the server and a cron tick) may
        # have added it first. That is the only failure tolerated.
        if not has_column():
            raise


class SaltMismatchError(RuntimeError):
    """The configured salt is not the one this database's arms were assigned with."""


def _refuse_a_second_salt(engine: Engine, salt: AssignmentSalt) -> None:
    """One database, one split. A salt is set before the first arm is stored.

    Mixing salts would either move customers already assigned or leave the old arms in
    place under a new name; and arms stored under the public salt may never be reused
    for a holdout (CLAUDE.md §15). Rows from before versions were recorded (NULL) were
    made with the public default, the only salt there was.
    """
    with engine.connect() as conn:
        stored = {v or PUBLIC_DEFAULT.version for (v,) in conn.execute(
            select(assignments.c.salt_version).distinct())}
    others = sorted(stored - {salt.version})
    if others:
        raise SaltMismatchError(
            f"this shadow database holds arms assigned under salt version(s) "
            f"{', '.join(others)}, but the configured salt is version {salt.version}. "
            f"A salt is set before the first arm is stored: point RECURA_SHADOW_DB at a "
            f"new database for the new salt, or restore the old salt setting.")


def chain_owner(table_name: str, row: dict) -> str:
    """Choose a receipt chain using only columns on the receipted row."""
    customer_id = row.get("customer_id")
    if customer_id:
        return customer_id
    if table_name == ledger_entries.name:
        state = row["observed_state"]
        if isinstance(state, str):
            state = json.loads(state)
        customer_id = state.get("customer_id")
        if customer_id:
            return customer_id
    if row.get("event_id"):
        return f"episode:{row['event_id']}"
    if row.get("correlation_key"):
        return f"episode:{row['correlation_key']}"
    return f"event:{row.get('receipt_id', 'unknown')}"


def _insert_missing(conn, table: Table, rows: list[dict], now: datetime) -> None:
    """Insert the rows not already there, in the caller's transaction."""
    key_columns = [c.name for c in table.primary_key.columns]
    for row in rows:
        if conn.execute(select(table).where(
                *(table.c[name] == row[name] for name in key_columns))).first() is None:
            conn.execute(table.insert().values(**row))
            hash_receipts.append(conn, table, row, chain_owner(table.name, row), now)


def _stop_query(event_id: str | None = None):
    query = select(episode_keys.c.event_id, stops.c.stop_reason, stops.c.occurred_at).join(
        stops, stops.c.correlation_key == episode_keys.c.correlation_key)
    if event_id is not None:
        query = query.where(episode_keys.c.event_id == event_id)
    return query


def _stop_times(conn, event_id: str | None = None) -> dict[str, list[datetime]]:
    """event_id -> when each stop on one of its correlation keys happened."""
    times: dict[str, list[datetime]] = {}
    for event, _, at in conn.execute(_stop_query(event_id)):
        times.setdefault(event, []).append(datetime.fromisoformat(at))
    return times


def _opening(entries: list[dict]) -> RiskEvent:
    """The failure an episode opened on, as its first ledger entry recorded it."""
    return RiskEvent.model_validate_json(entries[0]["observed_state"])


@dataclass(frozen=True)
class _Episode:
    """The few fields the summary needs, read from one ledger row."""

    event_id: str
    opened_at: datetime
    amount: int
    reason: str | None
    merchant_bug: bool
    action_label: str
    blocked_by: str | None
    executed: bool

    @classmethod
    def from_row(cls, row) -> _Episode:
        state = RiskEvent.model_validate_json(row["observed_state"])
        decision = Decision.model_validate_json(row["decision"])
        verdict = PolicyVerdict.model_validate_json(row["policy_verdict"])
        result = ActionResult.model_validate_json(row["action_result"])
        blocked = is_blocked(decision, verdict)
        return cls(
            event_id=row["event_id"],
            opened_at=state.observed_at,
            amount=state.amount_paise,
            reason=state.razorpay_error.reason if state.razorpay_error else None,
            merchant_bug=decision.recoverability is Recoverability.MERCHANT_CONFIG,
            action_label=BLOCKED_LABEL if blocked else decision.action.value,
            blocked_by=verdict.rules_blocked[0].rule_id if blocked else None,
            executed=result.executed,
        )


def _outcomes(opened: dict[str, datetime], stop_rows) -> dict[str, ShadowOutcome]:
    """event_id -> how its episode ended, for the episodes that have ended.

    The earliest qualifying stop wins. Money arriving and a later cancellation is a
    recovered episode; a cancellation and then money is not.
    """
    earliest: dict[str, tuple[datetime, str]] = {}
    for event_id, reason, at in stop_rows:
        if event_id not in opened:
            continue
        stop = datetime.fromisoformat(at), reason
        if (stop[0] >= opened[event_id]
                and (event_id not in earliest or stop < earliest[event_id])):
            earliest[event_id] = stop
    return {event_id: ShadowOutcome(reason, at) for event_id, (at, reason) in earliest.items()}


def _per_customer(episodes: list[_Episode], paid_ids: set[str],
                  assigned: dict[str, tuple[str, str]]) -> dict[str, list[tuple[int, int]]]:
    """arm -> one (paid, episodes) pair per customer. The customer is the unit that was
    randomised, so it is the unit that gets resampled."""
    tally: dict[str, dict[str, list[int]]] = {TREATMENT: {}, HOLDOUT: {}}
    for episode in episodes:
        if episode.event_id not in assigned:
            continue
        customer_id, arm = assigned[episode.event_id]
        counts = tally[arm].setdefault(customer_id, [0, 0])
        counts[0] += episode.event_id in paid_ids
        counts[1] += 1
    return {arm: [(paid, n) for paid, n in customers.values()]
            for arm, customers in tally.items()}


def _aa_check(per_customer: dict[str, list[tuple[int, int]]]) -> AACheck | None:
    """Bootstrap the difference in paid-unaided rate, resampling whole customers.

    Seeded, so the same ledger always prints the same interval.
    """
    treatment, holdout = per_customer[TREATMENT], per_customer[HOLDOUT]
    if min(len(treatment), len(holdout)) < MIN_CUSTOMERS_PER_ARM:
        return None

    rng = np.random.default_rng(BOOTSTRAP_SEED)

    def resampled_rates(rows: list[tuple[int, int]]) -> np.ndarray:
        paid, n = np.array(rows, dtype=np.int64).T
        rates = np.empty(BOOTSTRAP_RESAMPLES)
        # One resample at a time: a (resamples x customers) index matrix is gigabytes
        # for a merchant with a hundred thousand customers.
        for i in range(BOOTSTRAP_RESAMPLES):
            picks = rng.integers(0, len(rows), size=len(rows))
            rates[i] = paid[picks].sum() / n[picks].sum()
        return rates

    def rate(rows: list[tuple[int, int]]) -> float:
        return sum(p for p, _ in rows) / sum(n for _, n in rows)

    spread = 100.0 * (resampled_rates(treatment) - resampled_rates(holdout))
    low, high = (float(q) for q in np.percentile(spread, [2.5, 97.5]))
    return AACheck(
        difference_pp=round(100.0 * (rate(treatment) - rate(holdout)), 2),
        ci_low_pp=round(low, 2), ci_high_pp=round(high, 2),
        consistent_with_zero=low <= 0.0 <= high,
    )


def _aa_lines(summary: ShadowSummary) -> list[str]:
    lines = ["", ("  A/A CHECK  (the split a live test would use; neither arm treated, "
                  "so they should match)")]
    for arm in summary.arms:
        share = 1000 * arm.paid_unaided // arm.episodes if arm.episodes else 0
        lines.append(f"    {arm.arm:<10} {arm.customers:>7,} customers {arm.episodes:>7,} "
                     f"failures   paid {share // 10}.{share % 10}%")
    check = summary.aa_check
    if check is None:
        lines.append(f"    no interval yet: needs {MIN_CUSTOMERS_PER_ARM} customers in each arm")
    else:
        verdict = ("consistent with zero" if check.consistent_with_zero
                   else "EXCLUDES ZERO - the split is not behaving as random; "
                        "do not run a live test on it")
        lines.append(f"    difference {check.difference_pp:+.2f}pp   95% CI "
                     f"[{check.ci_low_pp:+.2f}, {check.ci_high_pp:+.2f}]   {verdict}")
    return lines


def render_text(summary: ShadowSummary) -> str:
    market = get_market()
    rule = "─" * 74
    lines = [
        "", rule, "  RECURA — shadow mode: decided and logged, nothing sent", rule,
        f"  failures seen            {summary.episodes:,}",
        f"  at risk                  {market.money(summary.at_risk_minor)}",
        f"  actions executed         {summary.executed:,}",
        (f"  later looks decided      {summary.follow_ups_decided:,}   "
         f"({summary.follow_ups_scheduled:,} still scheduled)"),
        "",
        "  WHAT CAME BACK WITH NOTHING SENT  (your existing process, not Recura)",
        (f"    paid                   {summary.paid_unaided:,}   "
         f"{market.money(summary.paid_unaided_minor)}"),
        f"    ended unpaid           {summary.ended_unpaid:,}",
        f"    still open             {summary.still_open:,}",
    ]
    if summary.episodes:
        share = 1000 * summary.paid_unaided // summary.episodes
        lines.append(f"    paid so far            {share // 10}.{share % 10}% of failures "
                     "- a floor while episodes are still open")
    for heading, rows in (("WHAT THE AGENT WOULD HAVE DONE FIRST", summary.actions),
                          ("WHAT THE POLICY CONTRACT REFUSED", summary.blocked_rules),
                          ("FAILURES CAUSED BY THE INTEGRATION", summary.merchant_bugs)):
        if rows:
            lines += ["", f"  {heading}"]
            lines += [f"    {b.label:<38}{b.events:>7,}  {market.money(b.amount_minor):>16}"
                      for b in rows]
    lines += _aa_lines(summary)
    lines += [
        "", rule,
        "  Proposed actions start from priors learned on the synthetic benchmark, not",
        "  on this traffic. The paid-unaided figure is real: it is the baseline a",
        "  live test with a holdout would have to beat.", "",
    ]
    return "\n".join(lines)


def render_episode(episode: ShadowEpisode) -> str:
    rule = "─" * 74
    lines = [
        "", rule, f"  RECURA — shadow episode {episode.event_id}", rule,
        f"  opened at        {episode.opened_at.isoformat()}",
        f"  customer         {episode.customer_id}",
        f"  at risk          {episode.amount_minor:,} {episode.currency} minor units",
        f"  failure reason   {episode.reason or 'unspecified'}",
        f"  payment method   {episode.method or 'unspecified'}",
        f"  assigned arm     {episode.arm or 'unassigned'}",
        "", f"  DECISIONS  (EV in {episode.currency} minor units)",
    ]
    for decision in episode.decisions:
        verdict = "allowed" if decision.allowed else "blocked"
        executed = str(decision.executed).lower()
        lines += [
            (f"    {decision.sequence}  {decision.decided_at.isoformat()}  "
             f"{decision.action.value}  {verdict}  executed {executed}"),
            f"       EV {decision.expected_value_minor:,}   {decision.rationale}",
        ]
        lines += [f"       {block.rule_id}  {block.reason}" for block in decision.rules_blocked]
        lines.append("       considered")
        lines += [f"         {c.action.value:<20} {c.expected_value_minor:>10,}"
                  for c in decision.considered]
    outcome = episode.outcome
    stop = f"{outcome.reason} at {outcome.occurred_at.isoformat()}" if outcome else "none"
    next_look = episode.next_look_at.isoformat() if episode.next_look_at else "none scheduled"
    lines += ["", f"  outcome          {stop}", f"  next look        {next_look}", rule, ""]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Summarise a shadow-mode ledger")
    ap.add_argument("--db", default=DEFAULT_DB_URL, help="SQLAlchemy URL of the shadow ledger")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--tick", action="store_true",
                      help="decide the follow-ups that are due, once, and exit")
    mode.add_argument("--episode", metavar="EVENT_ID", help="show one recorded shadow episode")
    args = ap.parse_args()
    if args.episode is not None:
        episode = read_episode(create_engine(args.db), args.episode, SystemClock())
        if episode is None:
            ap.exit(1, f"No shadow episode for event {args.episode!r}\n")
        print(render_episode(episode))
        return
    recorder = ShadowRecorder(Ledger(url=args.db), assignment_salt=salt_from_env())
    if args.tick:
        print(f"decided {recorder.tick()} follow-ups; {recorder.pending()} still scheduled")
        return
    print(render_text(recorder.summary()))


if __name__ == "__main__":
    main()
