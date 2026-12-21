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

Payment, dispute, late-authorisation and broken-promise flags have no record yet and still
come from the caller only (docs/DATA_HANDLING.md lists every field's source).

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

from pydantic import BaseModel, ConfigDict, Field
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


@dataclass
class OperatorRecords:
    """The four record tables in the contract check's database. Insert-only, by trigger,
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
        if record.ref:
            earlier = self._by_ref(table, record.ref)
            if earlier is not None:
                return self._repeat(table, earlier, record)
        record_id = uuid.uuid4().hex
        try:
            row = {"record_id": record_id, "customer_id": record.customer_id,
                   "ref": record.ref, "recorded_at": _stored(now),
                   **{**values, "at": _stored(at)}}
            with self.engine.begin() as conn:
                conn.execute(table.insert().values(**row))
                receipts.append(conn, table, row, record.customer_id, now)
        except IntegrityError as exc:
            if record.ref and (earlier := self._by_ref(table, record.ref)):
                return self._repeat(table, earlier, record)
            raise RecordRejected(str(exc.orig)) from exc
        return RecordStored(record_id=record_id, already_recorded=False)

    def _by_ref(self, table: Table, ref: str) -> dict | None:
        with self.engine.begin() as conn:
            row = conn.execute(select(table).where(table.c.ref == ref)).mappings().first()
        return dict(row) if row else None

    @staticmethod
    def _repeat(table: Table, earlier: dict, record: _Record) -> RecordStored:
        if earlier["customer_id"] != record.customer_id:
            raise RecordRejected(f"ref {record.ref!r} already identifies another "
                                 f"customer's record in {table.name}")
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

    # -- reading --------------------------------------------------------------------

    def _rows(self, table: Table, customer_id: str, now: datetime) -> list[dict]:
        """A customer's rows dated at or before `now`, oldest first."""
        with self.engine.begin() as conn:
            rows = conn.execute(select(table).where(table.c.customer_id == customer_id)
                                ).mappings().all()
        dated = [{**r, "at": _read(r["at"])} for r in rows]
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
