"""The advisory MCP server (src/mcp_server.py): an AI agent's gate before it acts.

What must hold: no tool accepts a fact about the customer, a missing fact never becomes
"allowed", no tool hands out the contract, and the server registers exactly the three
advisory tools.
"""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine

import src.mcp_server as m
from src.clock import VirtualClock
from src.policy.check import PolicyCheckLog
from src.policy.records import ConsentRecord, PreDebitNoticeRecord
from tests.test_cli import NOW

# Names a tool parameter must never have: each is a fact an agent could invent.
FACT_WORDS = ("consent", "opted", "opt", "attempts", "attempt", "notice", "paid", "disputed",
              "dispute", "late", "promise", "contacts", "history", "today", "spend", "state")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(m, "_clock", VirtualClock(NOW))
    monkeypatch.setattr(m, "_log", None)


mcp = pytest.importorskip("mcp.server.mcpserver")


def tools():
    return {t.name: t for t in asyncio.run(m.build().list_tools())}


def test_the_server_offers_exactly_three_advisory_tools():
    assert set(tools()) == {"classify_failure", "check_action", "preview_decision"}


def test_no_tool_takes_a_fact_about_the_customer():
    for name, tool in tools().items():
        for param in tool.input_schema.get("properties", {}):
            tokens = set(param.split("_"))
            assert not any(w in tokens or param.startswith(w) for w in FACT_WORDS), (
                f"{name} takes {param}")


def test_the_instructions_say_what_the_server_will_not_do():
    server = m.build()
    for phrase in ("never sends a message or moves money", "unstable until 1.0",
                   "not permission"):
        assert phrase in server.instructions


def test_check_action_with_no_records_never_allows():
    for action, extra in (("NUDGE", {"channel": "sms", "template_id": "tpl_funds_01"}),
                          ("RETRY_SCHEDULED", {}), ("ESCALATE_HUMAN", {})):
        result = m.check_action("e1", "c1", action, 49900,
                                (NOW - timedelta(days=1)).isoformat(), **extra)
        assert result["answer"] in {"blocked", "cannot_check"} and not result["allowed"]


def test_check_action_reads_records_and_still_names_what_it_cannot_check(monkeypatch):
    log = PolicyCheckLog(create_engine("sqlite://", future=True))
    log.records.consent(ConsentRecord(customer_id="c1", channel="sms", status="given",
                                      at=NOW - timedelta(days=3)), NOW)
    log.records.pre_debit_notice(PreDebitNoticeRecord(
        customer_id="c1", mandate_id="mdt_1", sequence=2, at=NOW - timedelta(hours=30)), NOW)
    monkeypatch.setattr(m, "_log", log)
    result = m.check_action("e1", "c1", "RETRY_NOW", 49900,
                            (NOW - timedelta(days=1)).isoformat(), source_type="mandate",
                            method="upi", mandate_id="mdt_1", sequence=2)
    assert result["answer"] == "cannot_check", result
    assert {u["needs"] for u in result["unchecked"]} == {
        "whether it has been paid", "whether it is disputed",
        "whether a late authorisation arrived", "whether a promise to pay was broken"}
    assert len(log.for_customer("c1")) == 1, "the question is recorded"


def test_a_structural_rule_still_blocks():
    result = m.check_action("e1", "c1", "RETRY_NOW", 49900,
                            (NOW - timedelta(days=1)).isoformat(), source_type="mandate",
                            method="upi", scheduled_at=None)
    at_peak = NOW.replace(hour=11)
    m._clock = VirtualClock(at_peak)
    peak = m.check_action("e1", "c1", "RETRY_NOW", 49900,
                          (at_peak - timedelta(days=1)).isoformat(), source_type="mandate",
                          method="upi")
    assert result["answer"] != "blocked" or result["blocked_by"]
    assert peak["answer"] == "blocked"
    assert [b["rule_id"] for b in peak["blocked_by"]] == ["retry.upi_autopay.peak_hours"]


def test_no_tool_returns_the_contract():
    outputs = json.dumps([
        m.classify_failure("insufficient_funds"),
        m.check_action("e1", "c1", "NUDGE", 49900, (NOW - timedelta(days=1)).isoformat(),
                       channel="sms", template_id="tpl_funds_01"),
        m.preview_decision("insufficient_funds", 249900, method="upi"),
    ])
    # Rule ids name the clause; the contract's sections, values and sources stay inside.
    for leak in ("provenance", '"contact": {', '"retry": {', '"merchant": {',
                 '"escalation": {', '"quiet_hours"', "policy.yaml"):
        assert leak not in outputs


def test_preview_prices_doing_nothing_and_proposes_no_contact():
    advice = m.preview_decision("insufficient_funds", 249900, method="upi")
    actions = {c["action"] for c in advice["considered"]}
    assert "NO_ACTION" in actions
    assert "NUDGE" not in actions, "no consent is on file, so no contact may be proposed"
    assert "check_action" in advice["note"]


def test_classify_reports_an_unknown_gateway_instead_of_raising():
    assert "error" in m.classify_failure("x", gateway="nope")
