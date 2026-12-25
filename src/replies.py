"""Reading a customer's reply to a payment reminder.

A customer answers an SMS or WhatsApp reminder with "STOP", "I'll pay on Friday", "I
already paid" or "this isn't my number". Each of those changes what a sender may do
next, and today a person has to read them. This module reads one reply, says what it
found, and lists the operator records it would support:

    opt_out          "stop", "unsubscribe", ...        -> an opt-out record
    promise_to_pay   "I will pay tomorrow"             -> a promise to pay, due then
    says_paid        "I already paid"                  -> a person checks the payment
    contests         "not mine", "fraud", "refund"     -> a person looks at it
    wrong_person     "wrong number"                    -> a person looks at it

It never writes a record and never sends anything. The operator reads the proposal and
posts the records it agrees with (POST /records/opt-out, /records/episode-events). Every
record it can propose only adds refusals: an opt-out stops contact, and a promise only
matters once it is broken. So a misreading can make a sender more cautious, never less.

Rules read the reply first, and they are deterministic. A model (the same providers as
diagnosis, src/decide/providers.py) is asked only when the caller passes one and the
rules found nothing. Its findings must quote the reply word for word or they are
dropped, and it can propose nothing the rules could not. Nothing here stores the reply.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .market import get_market

Intent = Literal["opt_out", "promise_to_pay", "says_paid", "contests", "wrong_person"]
MAX_REPLY_LENGTH = 2000
# A promise dated further out than this is treated as a promise with no usable date.
MAX_PROMISE_DAYS = 31
PROMPT_PATH = Path(__file__).parent / "decide" / "prompts" / "reply.md"

# Operational keyword lists, in English. A starting point for an operator to extend,
# not a reading of any regulation.
_OPT_OUT = re.compile(
    r"\b(stop|unsubscribe|opt[\s-]?out|do not (?:contact|message|text|call)|"
    r"don'?t (?:contact|message|text|call)|no more (?:messages|texts|calls))\b", re.IGNORECASE)
_SAYS_PAID = re.compile(
    r"\b(already paid|i(?:'ve| have)? paid|payment (?:is )?(?:done|made|completed)|"
    r"paid (?:it|already|yesterday|today))\b", re.IGNORECASE)
_CONTESTS = re.compile(
    r"\b(not mine|never (?:signed up|subscribed)|did(?:n'?t| not) (?:authori[sz]e|sign up)|"
    r"fraud|scam|refund)\b", re.IGNORECASE)
_WRONG_PERSON = re.compile(r"\b(wrong (?:number|person)|who is this)\b", re.IGNORECASE)
_PROMISE = re.compile(
    r"\b(?:i(?:'ll| will| shall)|will|going to)\s+pay"
    r"(?:\s+(?:it|this|you|the amount))?(?:\s+(?:by|on|before))?"
    r"(?:\s+(?P<when>today|tonight|tomorrow|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday))?\b", re.IGNORECASE)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_PATTERNS: tuple[tuple[Intent, re.Pattern], ...] = (
    ("opt_out", _OPT_OUT), ("says_paid", _SAYS_PAID),
    ("contests", _CONTESTS), ("wrong_person", _WRONG_PERSON))


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Intent
    evidence: str = Field(min_length=1, max_length=200)   # the reply's own words
    due_at: datetime | None = None                       # a promise's due time, if any


class ProposedRecord(BaseModel):
    """A record the reading supports. The operator decides whether to post it."""

    endpoint: Literal["/records/opt-out", "/records/episode-events"]
    body: dict


class ReplyReading(BaseModel):
    source: Literal["rules", "model", "none"]
    findings: tuple[Finding, ...]
    proposed: tuple[ProposedRecord, ...]
    needs_person: tuple[str, ...]


class _ModelFindings(BaseModel):
    """What the model is asked to return."""

    findings: list[Finding]


def _end_of(day, tz) -> datetime:
    return datetime.combine(day, time(23, 59), tzinfo=tz)


def promise_due(when: str | None, received_at: datetime) -> datetime | None:
    """The end of the market day a promise names, or None when it names no day."""
    if not when:
        return None
    tz = get_market().timezone
    today = received_at.astimezone(tz).date()
    word = when.lower()
    if word in ("today", "tonight"):
        return _end_of(today, tz)
    if word == "tomorrow":
        return _end_of(today + timedelta(days=1), tz)
    ahead = (_WEEKDAYS.index(word) - today.weekday()) % 7
    return _end_of(today + timedelta(days=ahead), tz)


def read_by_rules(text: str, received_at: datetime) -> tuple[Finding, ...]:
    found = [Finding(intent=intent, evidence=m.group(0))
             for intent, pattern in _PATTERNS if (m := pattern.search(text))]
    if m := _PROMISE.search(text):
        found.append(Finding(intent="promise_to_pay", evidence=m.group(0).strip(),
                             due_at=promise_due(m.group("when"), received_at)))
    return tuple(found)


def _usable(finding: Finding, text: str, received_at: datetime) -> Finding | None:
    """A model's finding, kept only if it quotes the reply; a due time outside the next
    MAX_PROMISE_DAYS is dropped, which leaves the promise for a person."""
    if finding.evidence.lower() not in text.lower():
        return None
    due = finding.due_at
    if due is not None:
        due = due if due.tzinfo else due.replace(tzinfo=get_market().timezone)
        if not received_at <= due <= received_at + timedelta(days=MAX_PROMISE_DAYS):
            due = None
    return finding.model_copy(update={"due_at": due})


def read_by_model(text: str, received_at: datetime, provider) -> tuple[Finding, ...]:
    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    user = f"Received: {received_at.isoformat()}\nReply:\n{text}"
    answer = provider.diagnose(prompt, user, _ModelFindings)
    kept = (_usable(f, text, received_at) for f in answer.findings)
    return tuple(f for f in kept if f is not None)


def _proposals(findings: tuple[Finding, ...], customer_id: str, event_id: str,
               received_at: datetime, ref: str | None
               ) -> tuple[tuple[ProposedRecord, ...], tuple[str, ...]]:
    proposed: list[ProposedRecord] = []
    person: list[str] = []
    at = received_at.isoformat()

    def tag(kind: str) -> str | None:
        return f"{ref}:{kind}" if ref else None

    for f in findings:
        if f.intent == "opt_out":
            proposed.append(ProposedRecord(endpoint="/records/opt-out", body={
                "customer_id": customer_id, "at": at, "ref": tag("opt_out")}))
        elif f.intent == "promise_to_pay" and f.due_at is not None:
            proposed.append(ProposedRecord(endpoint="/records/episode-events", body={
                "customer_id": customer_id, "event_id": event_id, "kind": "promise_to_pay",
                "at": at, "due_at": f.due_at.isoformat(), "ref": tag("promise")}))
        elif f.intent == "promise_to_pay":
            person.append(f"promised to pay without a date: {f.evidence!r}")
        elif f.intent == "says_paid":
            person.append(f"says it is paid; check before any retry: {f.evidence!r}")
        elif f.intent == "contests":
            person.append(f"contests the charge: {f.evidence!r}")
        else:
            person.append(f"says this is the wrong person: {f.evidence!r}")
    return tuple(proposed), tuple(person)


def read_reply(text: str, *, customer_id: str, event_id: str, received_at: datetime,
               ref: str | None = None, provider=None) -> ReplyReading:
    """Read one reply. With `provider`, a model reads what the rules could not."""
    from .decide.providers import ProviderUnavailable

    if not text.strip() or len(text) > MAX_REPLY_LENGTH:
        raise ValueError(f"a reply must be 1 to {MAX_REPLY_LENGTH} characters")
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=get_market().timezone)
    findings: tuple[Finding, ...] = read_by_rules(text, received_at)
    source: Literal["rules", "model", "none"] = "rules"
    if not findings and provider is not None:
        try:
            findings, source = read_by_model(text, received_at, provider), "model"
        except (ProviderUnavailable, ValueError):
            findings = ()
    if not findings:
        source = "none"
    proposed, person = _proposals(findings, customer_id, event_id, received_at, ref)
    return ReplyReading(source=source, findings=findings, proposed=proposed,
                        needs_person=person)
