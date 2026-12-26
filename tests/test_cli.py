"""The `recura` command and the facts-free gate behind it (src/cli.py, src/policy/unknowns.py).

The command is what an agent, or a person, runs. It takes the proposal and nothing about
the customer, so these tests pin the promise that matters: an unknown fact never becomes
"allowed".
"""

import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine

from src.cli import main, parser
from src.clock import IST
from src.models import ActionType
from src.policy.check import PolicyCheckLog
from src.policy.engine import rule_ids
from src.policy.records import ConsentRecord
from src.policy.unknowns import FACT_RULES, GateProposal, gate_check

NOW = datetime(2026, 3, 10, 14, 0, tzinfo=IST)

# Rules that read only the proposal and the contract, never a fact about the customer.
STRUCTURAL = {
    "contact.quiet_hours", "contact.require_registered_template",
    "retry.forbidden_for_classes", "retry.forbidden_for_recoverability",
    "retry.upi_autopay.peak_hours", "escalation.to_human_above_paise",
    # The proposal states when the episode began; that is part of what is proposed.
    "episode.max_days",
    # The Reserve Pay block is part of the proposal, and can only add a refusal.
    "retry.upi_reserve_pay.debit_within_block",
}


def run(capsys, *argv) -> tuple[int, str]:
    code = main(list(argv))
    return code, capsys.readouterr().out


def test_every_rule_is_either_structural_or_names_the_fact_it_reads():
    """A new rule must be classified, or the gate could answer "allowed" on a guess."""
    assert set(rule_ids()) == STRUCTURAL | set(FACT_RULES)


def test_classify_explains_a_code(capsys):
    code, out = run(capsys, "classify", "--gateway", "stripe", "--code", "insufficient_funds",
                    "--json")
    data = json.loads(out)
    assert code == 0 and data["failure_class"] == "FUNDS" and data["mapped"]


def test_classify_names_an_unknown_gateway(capsys):
    assert main(["classify", "--gateway", "nope", "--code", "x"]) == 2


def test_a_contact_with_no_records_cannot_be_checked_and_exits_3(capsys):
    code, out = run(capsys, "check", "--action", "NUDGE", "--channel", "sms", "--template",
                    "tpl_funds_01", "--amount", "49900", "--at", NOW.isoformat(), "--json")
    data = json.loads(out)
    assert code == 3 and data["answer"] == "cannot_check" and not data["allowed"]
    assert {u["rule_id"] for u in data["unchecked"]} >= {"contact.require_consent",
                                                         "episode.stop_on_payment"}


def test_a_structural_block_is_a_block_and_exits_4(capsys):
    code, out = run(capsys, "check", "--action", "RETRY_NOW", "--source", "mandate",
                    "--method", "upi", "--amount", "49900",
                    "--at", NOW.replace(hour=11).isoformat())
    assert code == 4 and out.startswith("BLOCKED") and "peak_hours" in out


@pytest.mark.parametrize("flag", ["--consented-channels", "--opted-out", "--attempts",
                                  "--pre-debit-notice", "--paid", "--customer-state"])
def test_check_takes_no_customer_facts(flag):
    options = {o for a in parser()._subparsers._group_actions[0].choices["check"]._actions
               for o in a.option_strings}
    assert flag not in options
    with pytest.raises(SystemExit):
        main(["check", "--action", "NUDGE", "--amount", "1", flag, "x"])


def test_the_gate_reads_what_operator_records_cover():
    log = PolicyCheckLog(create_engine("sqlite://", future=True))
    log.records.consent(ConsentRecord(customer_id="c1", channel="sms", status="given",
                                      at=NOW - timedelta(days=3)), NOW)
    result = gate_check(GateProposal(
        event_id="e1", customer_id="c1", action="NUDGE", amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), channel="sms",
        template_id="tpl_funds_01"), NOW, log)
    assert result.answer == "cannot_check"
    assert {u.needs for u in result.unchecked} == {
        "whether it has been paid", "whether it is disputed",
        "whether a late authorisation arrived", "whether a promise to pay was broken"}


@settings(max_examples=80, deadline=None)
@given(action=st.sampled_from([a for a in ActionType if a is not ActionType.NO_ACTION]),
       channel=st.sampled_from([None, "sms", "whatsapp", "email", "voice"]),
       source=st.sampled_from(["payment", "checkout", "mandate", "invoice"]),
       hour=st.integers(0, 23), records=st.booleans())
def test_a_missing_fact_never_yields_allowed(action, channel, source, hour, records):
    """Whatever is proposed, a gate with no source for the payment-status facts can say
    blocked or cannot check, and never allowed."""
    if action is ActionType.NUDGE and channel is None:
        channel = "email"
    log = PolicyCheckLog(create_engine("sqlite://", future=True)) if records else None
    result = gate_check(GateProposal(
        event_id="e1", customer_id="c1", action=action, amount_paise=49900,
        episode_started_at=NOW - timedelta(days=1), source_type=source, channel=channel,
        template_id="tpl_funds_01", mandate_id="m1", sequence=1),
        NOW.replace(hour=hour), log)
    assert result.answer in {"blocked", "cannot_check"}
    assert not result.allowed


def test_importing_the_installed_name_reads_no_env_file(tmp_path):
    """Imported as `recura`, the package must not load .env or touch the environment."""
    (tmp_path / "probe.py").write_text(
        "import os, json\nbefore = dict(os.environ)\nimport recura, recura.policy.check\n"
        "print(json.dumps(dict(os.environ) == before))\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("RECURA_")}
    out = subprocess.run([sys.executable, str(tmp_path / "probe.py")], capture_output=True,
                         text=True, env=env, cwd=tmp_path, check=True).stdout
    assert out.strip() == "true"


def test_rules_status_names_the_text_in_force_before_a_rule_takes_effect(capsys):
    """The contact window's 2026 text starts on 1 January 2027; until then the 2025
    Directions' para 445 holds the same window, and `rules status` says so."""
    assert main(["rules", "status"]) == 0
    out = capsys.readouterr().out
    assert "in force from 2027-01-01; until then para 445 of" in out
    assert main(["rules", "status", "--json"]) == 0
    (row,) = [r for r in json.loads(capsys.readouterr().out)
              if r["rule_id"] == "contact.quiet_hours"]
    assert row["before_effective"]["clause"].startswith("para 445")


@pytest.mark.parametrize("doc", [
    "README.md",
    pytest.param("docs/USAGE.md", marks=pytest.mark.skipif(
        bool(os.getenv("RECURA_BENCH_IMAGE_BUILD")),
        reason="docs are not in the benchmark image's build context")),
])
def test_the_documented_check_answers_what_the_docs_say(capsys, doc):
    text = Path(doc).read_text(encoding="utf-8").replace("\\\n", " ")
    command = re.search(r"^recura (check --action RETRY_NOW .*)$", text, re.MULTILINE)[1]
    argv = shlex.split(command, comments=True)
    assert run(capsys, *argv)[0] == 3
    argv[argv.index("--at") + 1] = argv[argv.index("--at") + 1].replace("14:00", "18:00")
    code, out = run(capsys, *argv)
    assert code == 4 and "peak_hours" in out


def test_mcp_without_its_extra_says_what_to_install(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.delitem(sys.modules, "mcp.server", raising=False)
    monkeypatch.delitem(sys.modules, "mcp.server.mcpserver", raising=False)
    assert main(["mcp"]) == 2
    assert "pip install 'recura[mcp]'" in capsys.readouterr().err


def test_mcp_does_not_blame_its_extra_for_another_missing_module(monkeypatch):
    def broken(db):
        raise ModuleNotFoundError("No module named 'psycopg'", name="psycopg")

    monkeypatch.setattr("src.mcp_server.serve", broken)
    with pytest.raises(ModuleNotFoundError, match="psycopg"):
        main(["mcp"])


def test_demo_writes_the_sample_report_and_counts_it(tmp_path, capsys):
    out = tmp_path / "demo.html"
    code, printed = run(capsys, "demo", "--out", str(out), "--json")
    data = json.loads(printed)
    assert code == 0 and data["sample_failures"] == 13 and data["integration_bugs"] == 2
    assert data["unrecognised_codes"] == 1
    assert "example_failures.csv" in out.read_text(encoding="utf-8")


def test_demo_does_not_overwrite_a_file_unless_told_to(tmp_path, capsys):
    out = tmp_path / "demo.html"
    out.write_text("mine")
    assert main(["demo", "--out", str(out)]) == 2
    assert out.read_text() == "mine"
    assert main(["demo", "--out", str(out), "--force"]) == 0
    assert "Open the report: file://" in capsys.readouterr().out
