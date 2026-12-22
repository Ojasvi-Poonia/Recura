import csv
import json
from pathlib import Path

from sqlalchemy import create_engine

from src.cli import main
from src.ingest.contact_audit import _pseudonym, audit, read_contacts, render_html, write_csv
from src.policy.check import PolicyCheckLog, policy_checks

ROOT = Path(__file__).resolve().parents[1]
KEY = b"test-only-audit-key"


def _csv(tmp_path, rows):
    path = tmp_path / "contacts.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(("customer_ref", "channel", "sent_at", "sender", "template_id"))
        writer.writerows(rows)
    return path


def test_each_contact_breach_and_passing_twin(tmp_path):
    path = _csv(tmp_path, [
        ("hours-bad", "sms", "2026-12-21T08:00:00+05:30", "s", "tpl"),
        ("hours-good", "sms", "2026-12-21T10:00:00+05:30", "s", "tpl"),
        ("gap", "sms", "2026-12-20T12:00:00+05:30", "s", "tpl"),
        ("gap", "sms", "2026-12-21T11:00:00+05:30", "s", "tpl"),
        ("gap-good", "sms", "2026-12-20T10:00:00+05:30", "s", "tpl"),
        ("gap-good", "sms", "2026-12-21T11:00:00+05:30", "s", "tpl"),
        ("weekly", "email", "2026-12-15T12:00:00+05:30", "s", ""),
        ("weekly", "email", "2026-12-16T12:00:00+05:30", "s", ""),
        ("weekly", "email", "2026-12-17T12:00:00+05:30", "s", ""),
        ("weekly", "email", "2026-12-18T12:00:00+05:30", "s", ""),
        ("weekly-good", "email", "2026-12-18T12:00:00+05:30", "s", ""),
        ("weekly-good", "email", "2026-12-19T12:00:00+05:30", "s", ""),
        ("weekly-good", "email", "2026-12-20T12:00:00+05:30", "s", ""),
        ("template-bad", "sms", "2026-12-21T10:00:00+05:30", "s", ""),
        ("template-good", "sms", "2026-12-21T10:00:00+05:30", "s", "tpl"),
    ])
    contacts, bad = read_contacts(str(path), KEY)
    report = audit(contacts, bad)
    found = {(x["customer_id"], x["rule_id"]) for x in report["breaches"]}
    assert {"contact.quiet_hours", "contact.min_hours_between",
            "contact.max_per_customer_per_7d", "contact.require_registered_template"} <= {
                rule for _, rule in found}
    assert (_pseudonym("hours-bad", KEY), "contact.quiet_hours") in found
    assert (_pseudonym("hours-good", KEY), "contact.quiet_hours") not in found
    assert (_pseudonym("template-bad", KEY),
            "contact.require_registered_template") in found
    assert (_pseudonym("template-good", KEY),
            "contact.require_registered_template") not in found
    assert (_pseudonym("gap", KEY), "contact.min_hours_between") in found
    assert (_pseudonym("gap-good", KEY), "contact.min_hours_between") not in found
    assert (_pseudonym("weekly", KEY), "contact.max_per_customer_per_7d") in found
    assert (_pseudonym("weekly-good", KEY), "contact.max_per_customer_per_7d") not in found


def test_bad_rows_and_no_raw_refs_in_all_outputs(tmp_path):
    ref = "private-raw-reference-7788"
    path = _csv(tmp_path, [(ref, "sms", "2026-12-21T08:00:00+05:30", "sender", "") ,
                           ("bad-ref", "sms", "2026-12-21T08:00:00", "sender", "")])
    contacts, bad = read_contacts(str(path), KEY)
    report = audit(contacts, bad)
    html = render_html(report)
    out = tmp_path / "breaches.csv"
    write_csv(str(out), report)
    outputs = html + out.read_text() + json.dumps(report)
    assert ref not in outputs and "bad-ref" not in outputs
    assert len(report["bad_rows"]) == 1


def test_db_lists_only_contacts_without_prior_allowed_check(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'gate.db'}")
    PolicyCheckLog(engine)
    # A deliberately pre-pseudonymized stored customer id is the documented join contract.
    existing = _pseudonym("known", KEY)
    with engine.begin() as conn:
        conn.execute(policy_checks.insert().values(check_id="a" * 32,
            checked_at="2026-12-21T10:00:00+05:30", event_id="evt", customer_id=existing,
            action="NUDGE", allowed=1, blocked_rules="[]",
            request=json.dumps({"action": "NUDGE", "channel": "email"}), history_used="{}"))
    path = _csv(tmp_path, [("known", "email", "2026-12-21T11:00:00+05:30", "s", ""),
                           ("unknown", "email", "2026-12-21T11:00:00+05:30", "s", "")])
    contacts, bad = read_contacts(str(path), KEY)
    result = audit(contacts, bad, db=f"sqlite:///{tmp_path / 'gate.db'}")
    assert [r["customer_id"] for r in result["no_prior_allowed_check"]] == [
        _pseudonym("unknown", KEY)]


def test_db_check_made_after_the_contact_does_not_cover_it(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'gate.db'}")
    PolicyCheckLog(engine)
    with engine.begin() as conn:
        conn.execute(policy_checks.insert().values(check_id="b" * 32,
            checked_at="2026-12-21T12:00:00+05:30", event_id="evt",
            customer_id=_pseudonym("late", KEY), action="NUDGE", allowed=1,
            blocked_rules="[]", request=json.dumps({"action": "NUDGE", "channel": "email"}),
            history_used="{}"))
    path = _csv(tmp_path, [("late", "email", "2026-12-21T11:00:00+05:30", "s", "")])
    contacts, bad = read_contacts(str(path), KEY)
    result = audit(contacts, bad, db=f"sqlite:///{tmp_path / 'gate.db'}")
    assert [r["customer_id"] for r in result["no_prior_allowed_check"]] == [
        _pseudonym("late", KEY)]


def test_cli_json(tmp_path, monkeypatch, capsys):
    path = ROOT / "data/samples/contact_log.csv"
    monkeypatch.setenv("RECURA_AUDIT_KEY", "synthetic-key")
    assert main(["contact-audit", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["contacts"] == 4
