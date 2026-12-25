"""Operator records: the facts a verdict rests on, written by the operator, not the caller.

The contract check used to take every fact about the customer from whoever asked. A
sender that wanted a yes could say the customer consented, never opted out, and had a
pre-debit notice two days ago. This module keeps those facts as records the operator
writes with the API key, in tables the database refuses to update or delete, and the
check reads them back.

    POST /records/consent             a consent given or withdrawn, per channel
    POST /records/opt-out             the customer asked not to be contacted
    POST /records/debit-attempts      a debit attempt on a mandate (or a payment retry)
    POST /records/pre-debit-notices   a pre-debit notice sent for a mandate
    POST /records/episode-events      a payment, dispute, late authorisation or promise
                                      to pay on one episode (its event id)

HOW A RECORD AND A CALLER'S REPORT COMBINE
Field by field, the stricter wins, so a caller can make an answer more cautious and never
less:

    consented channels   the channels both the record and the caller say are consented;
                         a customer with no consent row has no consent
    opted out            either says so; a consent given after the last opt-out lifts it
    opted out at         the later of the two
    attempts             the higher count (per event; per mandate sequence when given)
    pre-debit notice     the record's latest notice for the mandate, or the caller's if
                         that is later; with no mandate id, or no notice on record, none
    daily counters       the higher of the caller's figure and the gate's own count of
                         what it allowed today
    paid, disputed,      either says so. A record can prove one of these true, never
    late authorised      false: with no record, the caller's report stands, and a surface
                         that takes no caller facts treats the fact as unknown
    broken promise       either says so; on record, the latest promise on the episode,
                         once its due time has passed with no payment recorded by then

docs/DATA_HANDLING.md lists every field's source.

A record is history: a withdrawal is a new row, not an edit, and the latest row for a
channel at or before the time asked decides. Nothing here is a model, and nothing here
acts.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, Integer, MetaData, String, Table, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from ..act.costs import direct_cost_paise
from ..ledger import receipts
from ..ledger.store import make_append_only
from ..market import get_market
from ..models import ActionType, Channel

MAX_ID_LENGTH = 64
MAX_CLOCK_SKEW = timedelta(minutes=5)

metadata = MetaData()


def _table(name: str, *columns: Column) -> Table:
    return Table(
        name, metadata,
        Column("record_id", String(32), primary_key=True),
        Column("customer_id", String(MAX_ID_LENGTH), nullable=False, index=True),
        *columns,
        Column("recorded_at", String(40), nullable=False),     # UTC
        # The operator's own id for this fact. Sending it twice records it once.
        Column("ref", String(MAX_ID_LENGTH), unique=True),
    )


consent_records = _table(
    "consent_records",
    Column("channel", String(16), nullable=False),
    Column("status", String(16), nullable=False),               # given | withdrawn
    Column("at", String(40), nullable=False),                   # UTC
)
opt_out_records = _table(
    "opt_out_records",
    Column("at", String(40), nullable=False),
)
debit_attempts = _table(
    "debit_attempts",
    Column("event_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("mandate_id", String(MAX_ID_LENGTH)),
    Column("sequence", Integer),
    Column("at", String(40), nullable=False),
)
pre_debit_notices = _table(
    "pre_debit_notices",
    Column("mandate_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("sequence", Integer),
    Column("at", String(40), nullable=False),
)
episode_events = _table(
    "episode_events",
    Column("event_id", String(MAX_ID_LENGTH), nullable=False, index=True),
    Column("kind", String(24), nullable=False),     # paid | disputed | late_authorised
    #                                                  | promise_to_pay
    Column("at", String(40), nullable=False),       # UTC
    Column("due_at", String(40)),                   # UTC; a promise to pay only
)

EpisodeEventKind = Literal["paid", "disputed", "late_authorised", "promise_to_pay"]


# --- what the operator sends ---------------------------------------------------------

class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    ref: str | None = Field(default=None, min_length=1, max_length=MAX_ID_LENGTH)


class ConsentRecord(_Record):
    channel: Channel
    status: Literal["given", "withdrawn"]
    at: datetime


class OptOutRecord(_Record):
    at: datetime


class DebitAttemptRecord(_Record):
    event_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    mandate_id: str | None = Field(default=None, min_length=1, max_length=MAX_ID_LENGTH)
    sequence: int | None = Field(default=None, ge=0)
    at: datetime


class PreDebitNoticeRecord(_Record):
    mandate_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    sequence: int | None = Field(default=None, ge=0)
    at: datetime


class EpisodeEventRecord(_Record):
    """Something that happened on one episode: the payment arrived, the customer
    disputed it, a late authorisation came in, or the customer promised to pay by
    `due_at`. Each can only end or hold the chase, never restart it."""

    event_id: str = Field(min_length=1, max_length=MAX_ID_LENGTH)
    kind: EpisodeEventKind
    at: datetime
    due_at: datetime | None = None

    @model_validator(mode="after")
    def _due_at_only_on_a_promise(self) -> EpisodeEventRecord:
        if (self.kind == "promise_to_pay") != (self.due_at is not None):
            raise ValueError("due_at is required on a promise_to_pay and taken on nothing else")
        if self.due_at is not None and _aware(self.due_at) < _aware(self.at):
            raise ValueError("due_at cannot be before the promise was made")
        return self


@dataclass(frozen=True)
class EpisodeFacts:
    """What the episode records prove true at a time. False means "not on record"."""

    paid: bool = False
    disputed: bool = False
    late_authorised: bool = False
    broken_promise_to_pay: bool = False

    def proven(self) -> tuple[str, ...]:
        return tuple(name for name in EPISODE_FACTS if getattr(self, name))


EPISODE_FACTS = ("paid", "disputed", "late_authorised", "broken_promise_to_pay")


class RecordStored(BaseModel):
    record_id: str
    already_recorded: bool


class RecordRejected(Exception):
    """A record that cannot be true, such as one dated in the future."""


# --- what the check reads back -------------------------------------------------------

class RecordsUsed(BaseModel):
    """What the record said, beside what the caller said, for the fields records cover."""

    consented_channels: tuple[Channel, ...]
    opted_out: bool
    opted_out_at: datetime | None
    attempts_made: int
    attempts_this_mandate_cycle: int | None      # None: no mandate id and sequence given
    pre_debit_notice_sent_at: datetime | None
    paid: bool = False
    disputed: bool = False
    late_authorised: bool = False
    broken_promise_to_pay: bool = False
    gate_actions_today: int
    gate_spend_today_paise: int
    gate_escalations_today: int
    # Fields where the caller claimed something the record does not support.
    caller_looser_on: tuple[str, ...] = ()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=get_market().timezone)


def _stored(value: datetime) -> str:
    return _aware(value).astimezone(UTC).isoformat()


def _read(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(get_market().timezone)


def _same(stored, sent) -> bool:
    """Whether a stored column holds what was sent; times compare as instants."""
    if isinstance(stored, str) and isinstance(sent, str) and "T" in stored and "T" in sent:
        try:
            return datetime.fromisoformat(stored) == datetime.fromisoformat(sent)
        except ValueError:
            pass
    return stored == sent


@dataclass
class OperatorRecords:
    """The record tables in the contract check's database. Insert-only, by trigger,
    and each row receipted (src/ledger/receipts.py)."""

    engine: Engine
    # The contract check's per-customer turn, so a record and a check for one customer
    # never write to that customer's receipt chain at once.
    turn: Callable[[str], AbstractContextManager] | None = None

    def __post_init__(self) -> None:
        metadata.create_all(self.engine)
        for table in metadata.tables:
            make_append_only(self.engine, table)

    # -- writing --------------------------------------------------------------------

    def _insert(self, table: Table, record: _Record, now: datetime, **values) -> RecordStored:
        if self.turn is None:
            return self._insert_now(table, record, now, **values)
        with self.turn(record.customer_id):
            return self._insert_now(table, record, now, **values)

    def _insert_now(self, table: Table, record: _Record, now: datetime,
                    **values) -> RecordStored:
        at = _aware(values["at"])
        if at > now + MAX_CLOCK_SKEW:
            raise RecordRejected(
                f"{at.isoformat()} is in the future; record a fact after it happens")
        fact = {"customer_id": record.customer_id, **values, "at": _stored(at)}
        if record.ref:
            earlier = self._by_ref(table, record.ref)
            if earlier is not None:
                return self._repeat(table, earlier, record, fact)
        record_id = uuid.uuid4().hex
        try:
            row = {"record_id": record_id, "ref": record.ref, "recorded_at": _stored(now),
                   **fact}
            with self.engine.begin() as conn:
                conn.execute(table.insert().values(**row))
                receipts.append(conn, table, row, record.customer_id, now)
        except IntegrityError as exc:
            if record.ref and (earlier := self._by_ref(table, record.ref)):
                return self._repeat(table, earlier, record, fact)
            raise RecordRejected(str(exc.orig)) from exc
        return RecordStored(record_id=record_id, already_recorded=False)

    def _by_ref(self, table: Table, ref: str) -> dict | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(table).where(table.c.ref == ref)).mappings().first()
        return dict(row) if row else None

    @staticmethod
    def _repeat(table: Table, earlier: dict, record: _Record, fact: dict) -> RecordStored:
        """The same ref sent again. It must be the same fact, or the second fact would be
        reported as recorded and silently dropped. A ref is unique within one table."""
        if earlier["customer_id"] != record.customer_id:
            raise RecordRejected(f"ref {record.ref!r} already identifies another "
                                 f"customer's record in {table.name}")
        if any(_same(earlier[k], v) is False for k, v in fact.items()):
            raise RecordRejected(f"ref {record.ref!r} already identifies a different "
                                 f"record in {table.name}; give a new fact a new ref")
        return RecordStored(record_id=earlier["record_id"], already_recorded=True)

    def consent(self, record: ConsentRecord, now: datetime) -> RecordStored:
        return self._insert(consent_records, record, now, channel=record.channel.value,
                            status=record.status, at=record.at)

    def opt_out(self, record: OptOutRecord, now: datetime) -> RecordStored:
        return self._insert(opt_out_records, record, now, at=record.at)

    def debit_attempt(self, record: DebitAttemptRecord, now: datetime) -> RecordStored:
        return self._insert(debit_attempts, record, now, event_id=record.event_id,
                            mandate_id=record.mandate_id, sequence=record.sequence,
                            at=record.at)

    def pre_debit_notice(self, record: PreDebitNoticeRecord, now: datetime) -> RecordStored:
        return self._insert(pre_debit_notices, record, now, mandate_id=record.mandate_id,
                            sequence=record.sequence, at=record.at)

    def episode_event(self, record: EpisodeEventRecord, now: datetime) -> RecordStored:
        due = None if record.due_at is None else _stored(record.due_at)
        return self._insert(episode_events, record, now, event_id=record.event_id,
                            kind=record.kind, at=record.at, due_at=due)

    # -- reading --------------------------------------------------------------------

    def _rows(self, table: Table, customer_id: str, now: datetime) -> list[dict]:
        """A customer's rows dated at or before `now`, oldest first."""
        with self.engine.begin() as conn:
            rows = conn.execute(select(table).where(table.c.customer_id == customer_id)
                                ).mappings().all()
        # Compared again here: a case-insensitive collation would match "CustA" to "custa".
        dated = [{**r, "at": _read(r["at"])} for r in rows if r["customer_id"] == customer_id]
        return sorted((r for r in dated if r["at"] <= now + MAX_CLOCK_SKEW),
                      key=lambda r: r["at"])

    def consented_channels(self, customer_id: str, now: datetime) -> tuple[Channel, ...]:
        latest: dict[str, str] = {}
        for row in self._rows(consent_records, customer_id, now):
            latest[row["channel"]] = row["status"]
        return tuple(Channel(c) for c, status in sorted(latest.items()) if status == "given")

    def opted_out(self, customer_id: str, now: datetime) -> tuple[bool, datetime | None]:
        """(opted out now, when the last opt-out was). A consent given after the last
        opt-out lifts it; the contract decides, through its own rules, whether that
        consent could lawfully have been sought."""
        outs = self._rows(opt_out_records, customer_id, now)
        if not outs:
            return False, None
        last_out = outs[-1]["at"]
        given_since = any(r["status"] == "given" and r["at"] > last_out
                          for r in self._rows(consent_records, customer_id, now))
        return not given_since, last_out

    def attempts(self, customer_id: str, event_id: str, mandate_id: str | None,
                 sequence: int | None, now: datetime) -> tuple[int, int | None]:
        rows = self._rows(debit_attempts, customer_id, now)
        on_event = sum(1 for r in rows if r["event_id"] == event_id)
        if mandate_id is None or sequence is None:
            return on_event, None
        return on_event, sum(1 for r in rows
                             if r["mandate_id"] == mandate_id and r["sequence"] == sequence)

    def last_notice(self, customer_id: str, mandate_id: str, sequence: int | None,
                    now: datetime) -> datetime | None:
        rows = [r for r in self._rows(pre_debit_notices, customer_id, now)
                if r["mandate_id"] == mandate_id
                and (sequence is None or r["sequence"] in (None, sequence))]
        return rows[-1]["at"] if rows else None


    def episode_facts(self, customer_id: str, event_id: str, now: datetime) -> EpisodeFacts:
        """What the episode's records prove at `now`. Only events dated at or before
        `now` count (the clock-skew allowance is for writing, not for answering).

        A promise is broken when the latest promise's due time has passed (strictly, as
        in the agent) with no payment recorded at or before it. A later payment does not
        unbreak it, though the payment then ends the episode. A newer promise replaces
        an older one: the customer agreed a new window."""
        rows = [r for r in self._rows(episode_events, customer_id, now)
                if r["event_id"] == event_id and r["at"] <= now]
        kinds = {r["kind"] for r in rows}
        promises = [r for r in rows if r["kind"] == "promise_to_pay"]
        broken = False
        if promises:
            # Compared as UTC instants: converting a far-future due time to the market's
            # zone can overflow.
            due = datetime.fromisoformat(promises[-1]["due_at"])
            paid_by_due = any(r["kind"] == "paid" and r["at"] <= due for r in rows)
            broken = now > due and not paid_by_due
        return EpisodeFacts(paid="paid" in kinds, disputed="disputed" in kinds,
                            late_authorised="late_authorised" in kinds,
                            broken_promise_to_pay=broken)


def gate_counts_today(checks: list[dict], now: datetime) -> tuple[int, int, int]:
    """(actions, spend in paise, escalations) the gate allowed on `now`'s market day.

    Every allowed check counts, sent or not: the gate cannot see what was sent, and an
    allowance it gave is the conservative figure. A released hold still counted when given.
    """
    from ..policy.check import ProposedAction  # check imports this module

    tz = get_market().timezone
    day = now.astimezone(tz).date()
    actions = spend = escalations = 0
    for row in checks:
        if not row["allowed"] or datetime.fromisoformat(row["checked_at"]).astimezone(
                tz).date() != day:
            continue
        action = ActionType(row["action"])
        if action is ActionType.NO_ACTION:
            continue
        actions += 1
        escalations += action is ActionType.ESCALATE_HUMAN
        asked = ProposedAction.model_validate_json(row["request"])
        if action is not ActionType.NUDGE or asked.channel is not None:
            spend += direct_cost_paise(action, asked.channel)
    return actions, spend, escalations
