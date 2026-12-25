"""The customer reply reader: what it finds, what it proposes, and what it never does."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from src.cli import main
from src.clock import IST
from src.decide.providers import NullProvider
from src.policy.records import EpisodeEventRecord, OptOutRecord
from src.replies import Finding, _ModelFindings, read_reply

WED = datetime(2026, 12, 23, 10, 0, tzinfo=IST)          # a Wednesday morning


def read(text, at=WED, **kw):
    return read_reply(text, customer_id="cus_1", event_id="pay_1", received_at=at, **kw)


@pytest.mark.parametrize("text", ["STOP", "please unsubscribe me", "Don't message me again",
                                  "no more texts", "opt-out"])
def test_an_opt_out_proposes_an_opt_out_record(text):
    reading = read(text, ref="msg_1")
    assert [f.intent for f in reading.findings] == ["opt_out"]
    (record,) = reading.proposed
    assert record.endpoint == "/records/opt-out"
    OptOutRecord.model_validate(record.body)
    assert record.body["ref"] == "msg_1:opt_out"


@pytest.mark.parametrize(("text", "day"), [
    ("I will pay today", 23), ("ok I'll pay tomorrow", 24), ("will pay it by Friday", 25),
    ("I'll pay on wednesday", 23), ("going to pay you on Monday", 28)])
def test_a_dated_promise_proposes_a_promise_due_at_the_end_of_that_day(text, day):
    (record,) = read(text).proposed
    assert record.endpoint == "/records/episode-events"
    event = EpisodeEventRecord.model_validate(record.body)
    assert event.kind == "promise_to_pay"
    assert event.due_at == datetime(2026, 12, day, 23, 59, tzinfo=IST)


def test_an_undated_promise_goes_to_a_person_not_a_record():
    reading = read("I will pay soon, sorry")
    assert reading.proposed == ()
    assert "without a date" in reading.needs_person[0]


@pytest.mark.parametrize(("text", "note"), [
    ("I already paid this", "check before any retry"),
    ("this is fraud, I never subscribed", "contests"),
    ("wrong number", "wrong person")])
def test_claims_a_record_cannot_settle_go_to_a_person(text, note):
    reading = read(text)
    assert reading.proposed == ()
    assert any(note in n for n in reading.needs_person)


@pytest.mark.parametrize("text", ["I will not pay", "thanks", "what is this for?",
                                  "I won't pay this"])
def test_a_reply_saying_none_of_these_proposes_nothing(text):
    reading = read(text)
    assert reading.source == "none" and reading.proposed == () and reading.needs_person == ()


def test_a_reply_can_say_several_things():
    reading = read("STOP texting. I'll pay tomorrow")
    assert {r.endpoint for r in reading.proposed} == {"/records/opt-out",
                                                       "/records/episode-events"}


def test_a_naive_time_is_read_in_the_market_zone():
    (record,) = read("I will pay today", at=datetime(2026, 12, 23, 10, 0)).proposed
    assert record.body["at"] == WED.isoformat()


@pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
def test_empty_or_oversized_replies_are_refused(text):
    with pytest.raises(ValueError):
        read(text)


class FakeModel:
    name = "fake"

    def __init__(self, findings):
        self.findings = findings
        self.calls = 0

    def diagnose(self, system_prompt, user_content, schema):
        assert schema is _ModelFindings
        self.calls += 1
        return _ModelFindings(findings=self.findings)


def test_the_model_is_asked_only_when_the_rules_find_nothing():
    model = FakeModel([Finding(intent="contests", evidence="STOP")])
    assert read("STOP", provider=model).source == "rules"
    assert model.calls == 0


def test_a_model_finding_must_quote_the_reply():
    model = FakeModel([Finding(intent="opt_out", evidence="leave me alone"),
                       Finding(intent="opt_out", evidence="unsubscribe")])
    reading = read("kindly leave me alone", provider=model)
    assert reading.source == "model"
    assert [f.evidence for f in reading.findings] == ["leave me alone"]


def test_a_model_due_time_outside_the_next_month_is_dropped():
    model = FakeModel([Finding(intent="promise_to_pay", evidence="next year",
                               due_at=WED + timedelta(days=400)),
                       Finding(intent="promise_to_pay", evidence="yesterday",
                               due_at=WED - timedelta(days=1))])
    reading = read("I can do it next year or yesterday", provider=model)
    assert reading.proposed == ()
    assert len(reading.needs_person) == 2


def test_no_model_available_reads_as_nothing_found():
    assert read("kindly leave me alone", provider=NullProvider()).source == "none"


def test_the_cli_prints_proposals_and_records_nothing(capsys):
    assert main(["read-reply", "STOP", "--customer", "c", "--event", "e",
                 "--at", "2026-12-23T10:00:00+05:30", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["proposed"][0]["endpoint"] == "/records/opt-out"


def test_the_cli_refuses_an_empty_reply(capsys):
    assert main(["read-reply", " ", "--customer", "c", "--event", "e"]) == 2
