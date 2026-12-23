"""`recura check` and the MCP server can name the UPI Reserve Pay block a debit draws on.

The block is the proposer's word, so it may only tighten an answer: naming a block can
add the block rule's refusal, and never lifts another rule or turns an unknown into
"allowed". An agent that invents a generous block gains nothing it would not have had
without one.
"""

import json
from datetime import timedelta

import pytest

import src.mcp_server as m
from src.cli import main
from src.clock import VirtualClock
from src.policy.unknowns import GateProposal
from tests.test_cli import NOW

RULE = "retry.upi_reserve_pay.debit_within_block"
AT = NOW.replace(hour=14, minute=0)   # outside the AutoPay peak windows
EXPIRES = (AT + timedelta(days=30)).isoformat()


def cli(capsys, *extra):
    code = main(["check", "--action", "RETRY_NOW", "--source", "mandate", "--method", "upi",
                 "--at", AT.isoformat(), "--json", *extra])
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip().startswith("{") else out)


def test_the_cli_refuses_a_debit_bigger_than_the_block(capsys):
    code, data = cli(capsys, "--amount", "60000", "--reserve-remaining", "50000",
                     "--reserve-expires", EXPIRES)
    assert code == 4 and data["answer"] == "blocked"
    assert [b["rule_id"] for b in data["blocked_by"]] == [RULE]


def test_the_cli_refuses_a_debit_on_a_revoked_block(capsys):
    code, data = cli(capsys, "--amount", "100", "--reserve-remaining", "50000",
                     "--reserve-expires", EXPIRES, "--reserve-revoked")
    assert code == 4 and RULE in {b["rule_id"] for b in data["blocked_by"]}


def test_a_debit_inside_the_block_is_still_not_allowed_on_the_blocks_word(capsys):
    code, data = cli(capsys, "--amount", "40000", "--reserve-remaining", "50000",
                     "--reserve-expires", EXPIRES)
    assert code == 3 and data["answer"] == "cannot_check"
    assert RULE not in {b["rule_id"] for b in data["blocked_by"]}


def test_the_cli_needs_both_the_remaining_amount_and_the_expiry(capsys):
    assert main(["check", "--action", "RETRY_NOW", "--source", "mandate", "--method", "upi",
                 "--amount", "100", "--reserve-remaining", "50000"]) == 2


def test_the_cli_refuses_a_block_on_anything_but_a_upi_mandate_debit(capsys):
    assert main(["check", "--action", "RETRY_NOW", "--method", "card", "--amount", "100",
                 "--reserve-remaining", "50000", "--reserve-expires", EXPIRES]) == 2


@pytest.fixture
def mcp(monkeypatch):
    monkeypatch.setattr(m, "_clock", VirtualClock(AT))
    monkeypatch.setattr(m, "_log", None)
    return m


def _mcp_debit(mcp, amount, **block):
    return mcp.check_action("e1", "c1", "RETRY_NOW", amount,
                            (AT - timedelta(days=1)).isoformat(), source_type="mandate",
                            method="upi", **block)


def test_the_mcp_tool_refuses_a_debit_bigger_than_the_block(mcp):
    result = _mcp_debit(mcp, 60000, reserve_remaining_paise=50000, reserve_expires_at=EXPIRES)
    assert result["answer"] == "blocked"
    assert [b["rule_id"] for b in result["blocked_by"]] == [RULE]


def test_the_mcp_tool_never_allows_on_the_blocks_word(mcp):
    result = _mcp_debit(mcp, 40000, reserve_remaining_paise=50000, reserve_expires_at=EXPIRES)
    assert result["answer"] == "cannot_check" and not result["allowed"]


def test_the_mcp_tool_names_a_half_given_block_as_an_error(mcp):
    result = _mcp_debit(mcp, 100, reserve_remaining_paise=50000)
    assert "error" in result and "Reserve Pay" in result["error"]


def test_the_gate_proposal_rejects_a_block_on_a_contact():
    with pytest.raises(ValueError, match="reserve_pay"):
        GateProposal(event_id="e", customer_id="c", action="NUDGE", amount_paise=1,
                     episode_started_at=AT, channel="sms",
                     reserve_pay={"remaining_paise": 1, "expires_at": EXPIRES})


@pytest.mark.parametrize("extra", [
    ["--reserve-revoked"],                                      # revoked, with no block
    ["--reserve-remaining", "50000", "--reserve-expires", ""],  # blank expiry
    ["--reserve-remaining", "50000", "--reserve-expires", "next tuesday"],
    ["--reserve-remaining", "-1", "--reserve-expires", EXPIRES],
])
def test_the_cli_answers_a_bad_block_with_exit_2(capsys, extra):
    assert main(["check", "--action", "RETRY_NOW", "--source", "mandate", "--method", "upi",
                 "--amount", "100", *extra]) == 2


@pytest.mark.parametrize("block", [
    {"reserve_revoked": True},
    {"reserve_remaining_paise": 50000, "reserve_expires_at": ""},
    {"reserve_remaining_paise": 50000, "reserve_expires_at": "next tuesday"},
    {"reserve_remaining_paise": -1, "reserve_expires_at": EXPIRES},
])
def test_the_mcp_tool_answers_a_bad_block_with_an_error(mcp, block):
    assert "error" in _mcp_debit(mcp, 100, **block)


def test_the_mcp_tool_refuses_a_block_on_a_card_debit_with_an_error(mcp):
    result = mcp.check_action("e1", "c1", "RETRY_NOW", 100,
                              (AT - timedelta(days=1)).isoformat(), method="card",
                              reserve_remaining_paise=50000, reserve_expires_at=EXPIRES)
    assert "reserve_pay" in result["error"]
