"""The customer reply reader: what it finds, what it proposes, and what it never does."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine

from src.cli import main
from src.clock import IST
from src.policy.check import PolicyCheckLog, check
from src.policy.records import (
    ConsentRecord,
    EpisodeEventRecord,
    OptOutRecord,
)
from src.replies import promise_due, read_reply
from tests.test_operator_records import NOW, WHO, nudge

WED = datetime(2026, 12, 23, 10, 0, tzinfo=IST)          # a Wednesday morning


def read(text, at=WED, **kw):
    return read_reply(text, customer_id="cus_1", event_id="pay_1", received_at=at, **kw)


def intents(reading):
    return [f.intent for f in reading.findings if not f.negated]


@pytest.mark.parametrize("text", ["STOP", "please unsubscribe me", "Don't message me again",
                                  "don\u2019t call me", "no more texts", "opt-out",
                                  "Stop calling, text me instead"])
def test_an_opt_out_proposes_an_opt_out_record(text):
    reading = read(text, ref="msg_1")
    assert intents(reading) == ["opt_out"]
    (record,) = reading.proposed
    assert record.endpoint == "/records/opt-out"
    assert OptOutRecord.model_validate(record.body).ref == "msg_1:opt_out"


@pytest.mark.parametrize(("text", "day"), [
    ("I will pay today", 23), ("ok I'll pay tomorrow", 24), ("will pay it by Friday", 25),
    ("I\u2019ll pay on Friday", 25), ("I'll pay on wednesday", 23),
    ("going to pay you on Monday", 28), ("I will pay before Friday", 24)])
def test_a_dated_promise_proposes_a_promise_due_at_the_end_of_that_day(text, day):
    (record,) = read(text).proposed
    assert record.endpoint == "/records/episode-events"
    event = EpisodeEventRecord.model_validate(record.body)
    assert event.kind == "promise_to_pay"
    assert event.due_at.astimezone(IST).date() == datetime(2026, 12, day).date()
    assert event.due_at > WED


def test_a_promise_for_a_day_that_has_ended_is_left_for_review():
    late = datetime(2026, 12, 23, 23, 59, 59, 999999, tzinfo=IST)
    assert promise_due(None, "today", late) is None
    assert promise_due("before", "today", WED) is None
    assert read("I will pay today", at=late).proposed == ()


def test_promise_due_reads_a_naive_time_in_the_market_zone():
    assert promise_due(None, "today", datetime(2026, 12, 23, 23, 0)).tzinfo is not None


def test_an_undated_promise_goes_for_review_not_a_record():
    reading = read("I will pay soon, sorry")
    assert reading.proposed == ()
    assert "without a date" in reading.for_review[0]


@pytest.mark.parametrize(("text", "note"), [
    ("I already paid this", "check before any retry"), ("Paid.", "check before any retry"),
    ("this is fraud, I never subscribed", "contests"), ("wrong number", "wrong person"),
    ("not me", "wrong person"), ("this isn't my number", "wrong person")])
def test_claims_a_record_cannot_settle_are_flagged_for_review(text, note):
    reading = read(text)
    assert reading.proposed == ()
    assert any(note in n for n in reading.for_review)


@pytest.mark.parametrize("text", [
    "I never said I will pay tomorrow", "I am not going to pay tomorrow",
    "I don't think I will pay Friday", "don't stop", "I haven't paid it",
    "maybe I will pay tomorrow"])
def test_a_match_inside_a_negation_proposes_nothing_and_is_flagged(text):
    reading = read(text)
    assert reading.proposed == ()
    assert reading.for_review and all("unclear" in n for n in reading.for_review)


@pytest.mark.parametrize("text", ["I will not pay", "thanks", "what is this for?",
                                  "I won't pay this"])
def test_a_reply_saying_none_of_these_proposes_nothing(text):
    reading = read(text)
    assert reading.proposed == () and reading.for_review == ()


def test_a_reply_can_say_several_things():
    reading = read("STOP texting. I'll pay tomorrow")
    assert {r.endpoint for r in reading.proposed} == {"/records/opt-out",
                                                       "/records/episode-events"}


def test_a_naive_time_is_read_in_the_market_zone():
    (record,) = read("STOP", at=datetime(2026, 12, 23, 10, 0)).proposed
    assert datetime.fromisoformat(record.body["at"]) == WED


def test_long_runs_of_space_do_not_break_the_reading():
    assert read("I will" + " " * 300 + "pay tomorrow").proposed


@pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
def test_empty_or_oversized_replies_are_refused(text):
    with pytest.raises(ValueError):
        read(text)


def test_a_ref_too_long_for_the_refs_built_on_it_is_refused():
    with pytest.raises(ValueError, match="too long"):
        read("STOP", ref="m" * 57)
    assert read("STOP", ref="m" * 55).proposed


def test_bad_ids_are_refused_by_the_record_models():
    with pytest.raises(ValueError):
        read_reply("STOP", customer_id="", event_id="pay_1", received_at=WED)


# -- the invariant: posting what it proposes never turns a refusal into an allowance --

REPLIES = ["STOP", "I'll pay tomorrow", "I never said I will pay tomorrow",
           "STOP. I will pay on Friday", "I already paid", "wrong number", "thanks"]


def _log(setup: str) -> PolicyCheckLog:
    log = PolicyCheckLog(create_engine("sqlite://", future=True))
    log.records.consent(ConsentRecord(customer_id=WHO, channel="sms", status="given",
                                      at=NOW - timedelta(days=200)), NOW)
    if setup == "broken_promise":
        log.records.episode_event(EpisodeEventRecord(
            customer_id=WHO, event_id="pay_1", kind="promise_to_pay",
            at=NOW - timedelta(days=5), due_at=NOW - timedelta(days=3)), NOW)
    if setup == "old_opt_out":
        log.records.opt_out(OptOutRecord(customer_id=WHO, at=NOW - timedelta(days=100)), NOW)
    return log


@pytest.mark.parametrize("setup", ["none", "broken_promise", "old_opt_out"])
@pytest.mark.parametrize("reply", REPLIES)
@pytest.mark.parametrize("proposal", [
    nudge(), nudge(opted_out=True).model_copy(update={"purpose": "consent_request"}),
    nudge().model_copy(update={"purpose": "consent_request"})])
def test_posting_the_proposed_records_never_lifts_a_refusal(setup, reply, proposal):
    log = _log(setup)
    before = check(proposal, NOW, log).allowed
    reading = read_reply(reply, customer_id=WHO, event_id="pay_1",
                         received_at=NOW - timedelta(hours=1), ref="msg_1")
    for record in reading.proposed:
        if record.endpoint == "/records/opt-out":
            log.records.opt_out(OptOutRecord.model_validate(record.body), NOW)
        else:
            log.records.episode_event(EpisodeEventRecord.model_validate(record.body), NOW)
    assert before or not check(proposal, NOW, log).allowed


# -- the command ------------------------------------------------------------------------

def test_the_cli_prints_proposals_and_records_nothing(capsys):
    assert main(["read-reply", "STOP", "--customer", "c", "--event", "e",
                 "--at", "2026-12-23T10:00:00+05:30", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["proposed"][0]["endpoint"] == "/records/opt-out"


def test_the_cli_reads_stdin(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("wrong number"))
    assert main(["read-reply", "-", "--customer", "c", "--event", "e"]) == 0
    assert "wrong person" in capsys.readouterr().out


def test_the_cli_needs_the_arrival_time_with_a_ref(capsys):
    assert main(["read-reply", "STOP", "--customer", "c", "--event", "e",
                 "--ref", "m1"]) == 2


def test_the_cli_refuses_an_empty_reply(capsys):
    assert main(["read-reply", " ", "--customer", "c", "--event", "e"]) == 2
