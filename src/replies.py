"""Reading a customer's reply to a payment reminder.

A customer answers an SMS or WhatsApp reminder with "STOP", "I'll pay on Friday", "I
already paid" or "this isn't my number". Each of those changes what a sender may do
next, and today a person has to read them. This module reads one reply, says what it
found, and lists the operator records it would support:

    opt_out          "stop", "unsubscribe", ...        -> an opt-out record
    promise_to_pay   "I will pay tomorrow"             -> a promise to pay, due then
    says_paid        "I already paid"                  -> flagged for a person
    contests         "not mine", "fraud", "refund"     -> flagged for a person
    wrong_person     "wrong number", "not me"          -> flagged for a person

A match inside a negation ("I never said I will pay", "don't stop") proposes nothing and
is flagged as unclear. It never writes a record and never sends anything, the reply
included: there is no model call. The operator posts the records it agrees with
(POST /records/opt-out, /records/episode-events). An opt-out only adds refusals, and a
promise only matters once it is broken, after which no record can unbreak it.

The keyword lists are English and operational: a starting point for an operator to
extend, not a reading of any regulation. A general "stop" is read as a full opt-out,
the stricter reading, even when the customer names one channel.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel

from .market import get_market
from .policy.records import MAX_ID_LENGTH, EpisodeEventRecord, OptOutRecord

Intent = Literal["opt_out", "promise_to_pay", "says_paid", "contests", "wrong_person"]
MAX_REPLY_LENGTH = 2000
MAX_EVIDENCE_LENGTH = 200
_REF_SUFFIXES = {"opt_out": ":opt_out", "promise_to_pay": ":promise"}

_OPT_OUT = re.compile(
    r"\b(stop|unsubscribe|opt[ -]?out|do not (?:contact|message|text|call)|"
    r"don'?t (?:contact|message|text|call)|no more (?:messages|texts|calls))\b",
    re.IGNORECASE)
_SAYS_PAID = re.compile(
    r"\b(already paid|i(?:'ve| have)? paid|payment (?:is )?(?:done|made|completed)|"
    r"paid (?:it|already|yesterday|today))\b|^(?:already )?paid\W*$", re.IGNORECASE)
_CONTESTS = re.compile(
    r"\b(not mine|never (?:signed up|subscribed)|did(?:n'?t| not) (?:authori[sz]e|sign up)|"
    r"fraud|scam|refund)\b", re.IGNORECASE)
_WRONG_PERSON = re.compile(
    r"\b(wrong (?:number|person)|who is this|not me|(?:is ?n'?t|not) my number)\b",
    re.IGNORECASE)
_PROMISE = re.compile(
    r"\b(?:i'll|i will|i shall|will|going to)( pay)(?: (?:it|this|you|the amount))?"
    r"(?: (?P<how>by|on|before))?(?: (?P<when>today|tonight|tomorrow|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday))?\b", re.IGNORECASE)
# Words that, earlier in the same clause, turn a match into its opposite or a maybe.
_NEGATION = re.compile(
    r"\b(not|never|no|don'?t|doesn'?t|didn'?t|won'?t|can'?t|cannot|haven'?t|hasn'?t|"
    r"isn'?t|wasn'?t|maybe|might|if)\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r"[.!?;,\n]")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_PATTERNS: tuple[tuple[Intent, re.Pattern], ...] = (
    ("opt_out", _OPT_OUT), ("says_paid", _SAYS_PAID), ("contests", _CONTESTS),
    ("wrong_person", _WRONG_PERSON), ("promise_to_pay", _PROMISE))


class Finding(BaseModel):
    intent: Intent
    evidence: str                       # the words matched, apostrophes and spaces evened
    due_at: datetime | None = None      # a promise's due time, when it names a day
    negated: bool = False               # matched inside a negation or a maybe


class ProposedRecord(BaseModel):
    """A record the reading supports, as the body to post. The operator decides."""

    endpoint: Literal["/records/opt-out", "/records/episode-events"]
    body: dict


class ReplyReading(BaseModel):
    findings: tuple[Finding, ...]
    proposed: tuple[ProposedRecord, ...]
    for_review: tuple[str, ...]


def _normalised(text: str) -> str:
    return " ".join(text.replace("\u2019", "'").replace("\u2018", "'").split())


def _end_of(day, tz) -> datetime:
    return datetime.combine(day, time.max, tzinfo=tz)


def promise_due(how: str | None, when: str | None, received_at: datetime) -> datetime | None:
    """The end of the market day a promise names ("before Friday": the day before), or
    None when it names no day, or a day that has already ended."""
    if not when:
        return None
    tz = get_market().timezone
    received = received_at if received_at.tzinfo else received_at.replace(tzinfo=tz)
    today = received.astimezone(tz).date()
    word = when.lower()
    if word in ("today", "tonight"):
        day = today
    elif word == "tomorrow":
        day = today + timedelta(days=1)
    else:
        day = today + timedelta(days=(_WEEKDAYS.index(word) - today.weekday()) % 7)
    if how and how.lower() == "before":
        day -= timedelta(days=1)
    due = _end_of(day, tz)
    return due if due > received else None


def _negated(text: str, start: int) -> bool:
    clause = _CLAUSE_END.split(text[:start])[-1]
    return bool(_NEGATION.search(clause))


def read_findings(text: str, received_at: datetime) -> tuple[Finding, ...]:
    found = []
    for intent, pattern in _PATTERNS:
        if not (m := pattern.search(text)):
            continue
        due = (promise_due(m.group("how"), m.group("when"), received_at)
               if intent == "promise_to_pay" else None)
        found.append(Finding(intent=intent, evidence=m.group(0)[:MAX_EVIDENCE_LENGTH],
                             due_at=due, negated=_negated(text, m.start())))
    return tuple(found)


def _ref(ref: str | None, intent: Intent) -> str | None:
    return None if ref is None else ref + _REF_SUFFIXES[intent]


def _review_note(f: Finding) -> str:
    if f.negated:
        return f"unclear ({f.intent}, inside a negation or a maybe): {f.evidence!r}"
    return {
        "promise_to_pay": f"promised to pay without a date: {f.evidence!r}",
        "says_paid": f"says it is paid; check before any retry: {f.evidence!r}",
        "contests": f"contests the charge: {f.evidence!r}",
        "wrong_person": f"says this is the wrong person: {f.evidence!r}",
    }[f.intent]


def _proposals(findings: tuple[Finding, ...], customer_id: str, event_id: str,
               received_at: datetime, ref: str | None
               ) -> tuple[tuple[ProposedRecord, ...], tuple[str, ...]]:
    proposed: list[ProposedRecord] = []
    review: list[str] = []
    for f in findings:
        if f.intent == "opt_out" and not f.negated:
            record = OptOutRecord(customer_id=customer_id, at=received_at,
                                  ref=_ref(ref, f.intent))
            proposed.append(ProposedRecord(endpoint="/records/opt-out",
                                           body=record.model_dump(mode="json")))
        elif f.intent == "promise_to_pay" and f.due_at is not None and not f.negated:
            record = EpisodeEventRecord(customer_id=customer_id, event_id=event_id,
                                        kind="promise_to_pay", at=received_at,
                                        due_at=f.due_at, ref=_ref(ref, f.intent))
            proposed.append(ProposedRecord(endpoint="/records/episode-events",
                                           body=record.model_dump(mode="json")))
        else:
            review.append(_review_note(f))
    return tuple(proposed), tuple(review)


def read_reply(text: str, *, customer_id: str, event_id: str, received_at: datetime,
               ref: str | None = None) -> ReplyReading:
    """Read one reply. `received_at` is when it arrived, and `ref` the message's own id:
    proposed records carry refs built on it, so posting them twice is harmless."""
    if not text.strip() or len(text) > MAX_REPLY_LENGTH:
        raise ValueError(f"a reply must be 1 to {MAX_REPLY_LENGTH} characters")
    if ref is not None and len(ref) + max(map(len, _REF_SUFFIXES.values())) > MAX_ID_LENGTH:
        raise ValueError(f"ref is too long; refs built on it must fit {MAX_ID_LENGTH} "
                         "characters")
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=get_market().timezone)
    findings = read_findings(_normalised(text), received_at)
    proposed, review = _proposals(findings, customer_id, event_id, received_at, ref)
    return ReplyReading(findings=findings, proposed=proposed, for_review=review)
