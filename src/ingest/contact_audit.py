"""Offline contact-log audit using the live policy engine.

Input columns are exactly customer_ref, channel, sent_at, sender, template_id.
Timestamps must include an ISO-8601 UTC offset. Customer references are used only
to build keyed pseudonyms and are never included in reports or validation errors.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import html
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..models import ActionType, CandidateEV, Channel, Decision, FailureClass, Recoverability
from ..policy.engine import EpisodeState, evaluate, load_policy

COLUMNS = ("customer_ref", "channel", "sent_at", "sender", "template_id")


@dataclass(frozen=True)
class Contact:
    customer_id: str
    channel: str
    sent_at: datetime
    sender: str
    template_id: str
    row: int


@dataclass(frozen=True)
class Breach:
    customer_id: str
    sent_at: str
    rule_id: str
    reason: str


def _key(key_file: str | None = None) -> bytes:
    value = Path(key_file).read_bytes().strip() if key_file else os.getenv("RECURA_AUDIT_KEY", "").encode()
    if not value:
        raise ValueError("set RECURA_AUDIT_KEY or pass --key-file")
    return value


def _pseudonym(ref: str, key: bytes) -> str:
    return hmac.new(key, ref.encode("utf-8"), hashlib.sha256).hexdigest()


def read_contacts(path: str, key: bytes) -> tuple[list[Contact], list[dict]]:
    contacts, bad = [], []
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != list(COLUMNS):
            raise ValueError("CSV header must be exactly: " + ",".join(COLUMNS))
        for number, row in enumerate(reader, 2):
            required = ("customer_ref", "channel", "sent_at", "sender")
            if None in row or any(not (row.get(c) or "").strip() for c in required):
                bad.append({"row": number, "error": "missing or extra/blank required cell"})
                continue
            try:
                when = datetime.fromisoformat(row["sent_at"].strip())
                if when.tzinfo is None or when.utcoffset() is None:
                    raise ValueError
                channel = Channel(row["channel"].strip().lower()).value
            except (ValueError, TypeError):
                bad.append({"row": number, "error": "invalid channel or ISO-8601 timestamp with offset"})
                continue
            contacts.append(Contact(_pseudonym(row["customer_ref"].strip(), key), channel,
                                    when, row["sender"].strip(),
                                    (row.get("template_id") or "").strip(), number))
    return contacts, bad


def audit(contacts: list[Contact], bad: list[dict], policy: dict | None = None,
          db: str | None = None) -> dict:
    contract = policy or load_policy()
    prior: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    if db:
        from sqlalchemy import create_engine, select

        from ..policy.check import PolicyCheckLog, policy_checks
        log = PolicyCheckLog(create_engine(db, future=True))
        with log.engine.connect() as conn:
            for row in conn.execute(select(policy_checks.c.customer_id,
                                           policy_checks.c.checked_at, policy_checks.c.request)
                                    .where(policy_checks.c.allowed == 1)):
                try:
                    request = json.loads(row.request)
                    checked_at = datetime.fromisoformat(row.checked_at)
                except (TypeError, ValueError):
                    continue
                if request.get("action") == ActionType.NUDGE.value and request.get("channel"):
                    prior[(row.customer_id, str(request["channel"]))].append(checked_at)
    groups: dict[str, list[Contact]] = defaultdict(list)
    for c in contacts:
        groups[c.customer_id].append(c)
    breaches: list[Breach] = []
    no_prior = []
    for customer, rows in groups.items():
        rows.sort(key=lambda c: (c.sent_at, c.row))
        for i, c in enumerate(rows):
            state = EpisodeState(event_id=f"audit-{c.row}", episode_started_at=c.sent_at,
                contacts_last_7d=sum(1 for prev in rows[:i]
                    if c.sent_at - prev.sent_at < timedelta(days=7)),
                last_contact_at=rows[i-1].sent_at if i else None)
            decision = Decision(event_id=state.event_id, failure_class=FailureClass.UNKNOWN,
                recoverability=Recoverability.CUSTOMER_RECOVERABLE, root_cause="sender log contact",
                action=ActionType.NUDGE, params={"channel": c.channel, "template_id": c.template_id,
                    "scheduled_at": c.sent_at}, expected_value_paise=0, p_recover=0,
                confidence=0, rationale="audit", considered=(CandidateEV(action=ActionType.NUDGE,
                    p_recover=0, gross_value_paise=0, direct_cost_paise=0,
                    attention_cost_paise=0, expected_value_paise=0),), decided_at=c.sent_at)
            verdict = evaluate(decision, state, c.sent_at, contract)
            found = {b.rule_id: b.reason for b in verdict.rules_blocked}
            # Quiet-hours is a modifying gate rule; an actual sent contact at that time
            # violates its allowed send time even though evaluate() offers a shift.
            if "contact.quiet_hours" in verdict.rules_modified:
                found["contact.quiet_hours"] = "Contact was sent during contract quiet hours."
            for rule_id, reason in found.items():
                breaches.append(Breach(customer, c.sent_at.isoformat(), rule_id, reason))
            # Only a check made at or before the send covers it: one asked afterwards
            # did not gate this contact.
            checks = prior.get((customer, c.channel), ())
            if db and not any(at <= c.sent_at for at in checks):
                no_prior.append({"customer_id": customer, "channel": c.channel,
                                 "sent_at": c.sent_at.isoformat()})
    return {"contacts": len(contacts), "bad_rows": bad, "breaches": [b.__dict__ for b in breaches],
            "no_prior_allowed_check": no_prior, "customers": len(groups)}


def render_html(report: dict) -> str:
    rows = "".join("<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in
        (b["customer_id"], b["sent_at"], b["rule_id"], b["reason"])) + "</tr>"
        for b in report["breaches"])
    bad = "".join(f"<li>Row {r['row']}: {html.escape(r['error'])}</li>" for r in report["bad_rows"])
    unchecked = "".join(f"<li><code>{html.escape(r['customer_id'])}</code> · "
                        f"{html.escape(r['channel'])} · {html.escape(r['sent_at'])}</li>"
                        for r in report["no_prior_allowed_check"])
    return ("<!doctype html><meta charset=utf-8><title>Contact audit</title>"
        "<style>body{font:15px/1.5 system-ui;max-width:960px;margin:2rem auto;color:#211}"
        "table{border-collapse:collapse;width:100%}td,th{padding:.5rem;border-bottom:1px solid #ddd;text-align:left}</style>"
        f"<h1>Contact audit</h1><p>{report['contacts']} valid contacts; {len(report['breaches'])} breaches.</p>"
        "<p>Customer references are keyed pseudonyms generated locally.</p>"
        "<table><tr><th>Customer pseudonym</th><th>Sent at</th><th>Rule</th><th>Reason</th></tr>"
        f"{rows}</table><h2>No prior allowed check</h2><ul>{unchecked}</ul>"
        f"<h2>Rows not audited</h2><ul>{bad}</ul>")


def write_csv(path: str, report: dict) -> None:
    with Path(path).open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=("customer_id", "sent_at", "rule_id", "reason"))
        writer.writeheader(); writer.writerows(report["breaches"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Audit sender contacts against policy.yaml")
    ap.add_argument("--file", required=True); ap.add_argument("--db"); ap.add_argument("--out")
    ap.add_argument("--csv-out"); ap.add_argument("--key-file"); ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        contacts, bad = read_contacts(args.file, _key(args.key_file))
        report = audit(contacts, bad, db=args.db)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr); return 2
    if args.out:
        html_path = Path(args.out)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_html(report), encoding="utf-8")
    if args.csv_out or args.out:
        csv_path = Path(args.csv_out or str(Path(args.out).with_suffix(".csv")))
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        write_csv(str(csv_path), report)
    print(json.dumps(report, indent=2) if args.json else
          f"{report['contacts']} contacts; {len(report['breaches'])} breaches; {len(report['bad_rows'])} bad rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
