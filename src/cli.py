"""The `recura` command.

    recura demo
    recura classify --gateway razorpay --code BAD_REQUEST_ERROR --reason insufficient_funds
    recura check --action NUDGE --channel sms --template tpl_funds_01 --amount 49900 ...
    recura rules status
    recura audit failures.csv [--psp stripe] [--major] [--out report.html]
    recura serve [--port 8000]
    recura mcp
    recura receipts keygen | recura receipts sign --db URL
    recura verify --db URL [--public-key HEX]
    recura lift --db URL [--since TIME]
    recura read-reply "I'll pay on Friday" --customer cus_1 --event pay_1

Every command takes --json. Nothing here sends a message or moves money.

`recura check` takes the proposal only. It accepts no consent, opt-out, attempt,
pre-debit or payment-status argument, because whoever runs the command (a person or an
agent) is not a record of those facts. With --db it reads the operator's records for the
facts they cover; every other rule that needs a fact answers "cannot check", which is
never an allowance.

v0.x interfaces are unstable until 1.0.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

from . import __version__

UNSTABLE = "v0.x interfaces are unstable until 1.0."


def _print(data: dict | list, as_json: bool, text: str) -> None:
    print(json.dumps(data, indent=2, default=str) if as_json else text)


def _now(at: str | None) -> datetime:
    from .clock import IST, SystemClock

    if not at:
        return SystemClock().now()
    when = datetime.fromisoformat(at)
    return when if when.tzinfo else when.replace(tzinfo=IST)


# -- classify ---------------------------------------------------------------------

def cmd_classify(args: argparse.Namespace) -> int:
    from .ingest.psp import ProfileError, load_profile
    from .models import ErrorObject
    from .taxonomy.mapping import MAPPING, classify

    try:
        profile = load_profile(args.gateway)
    except ProfileError as exc:
        print(exc, file=sys.stderr)
        return 2
    code = args.reason or args.code
    reason = profile.reason_for(code)
    mapping = classify(ErrorObject(code=args.code, reason=reason, source=args.failure_source),
                       args.source)
    data = {"gateway": profile.key, "code": code, "reason": reason,
            "mapped": reason in MAPPING, "failure_class": mapping.failure_class.value,
            "recoverability": mapping.recoverability.value,
            "min_retry_delay_hours": mapping.min_retry_delay_hours, "note": mapping.note}
    text = (f"{profile.name} {code} -> {reason}\n"
            f"  failure class   {mapping.failure_class.value}\n"
            f"  recoverability  {mapping.recoverability.value}"
            + ("" if data["mapped"] else "\n  (not in the transcribed list: handled as UNKNOWN)")
            + (f"\n  {mapping.note}" if mapping.note else ""))
    _print(data, args.json, text)
    return 0


# -- check ------------------------------------------------------------------------

def cmd_check(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from .policy.unknowns import GateProposal, gate_check, reserve_pay_block

    now = _now(args.at)
    try:
        block = reserve_pay_block(args.reserve_remaining, args.reserve_expires,
                                   args.reserve_revoked)
        proposal = GateProposal(
            event_id=args.event, customer_id=args.customer, action=args.action.upper(),
            amount_paise=args.amount,
            episode_started_at=_now(args.episode_started) if args.episode_started else now,
            source_type=args.source, failure_reason=args.reason, method=args.method,
            mandate_id=args.mandate, sequence=args.sequence, channel=args.channel,
            template_id=args.template,
            scheduled_at=_now(args.scheduled) if args.scheduled else None,
            purpose="consent_request" if args.consent_request else "recovery",
            reserve_pay=block)
    except (ValidationError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    log = None
    if args.db:
        from sqlalchemy import create_engine

        from .policy.check import PolicyCheckLog
        log = PolicyCheckLog(create_engine(args.db, future=True))
    result = gate_check(proposal, now, log)
    _print(result.model_dump(mode="json"), args.json, result.summary())
    return {"allowed": 0, "cannot_check": 3, "blocked": 4}[result.answer]


# -- rules status -----------------------------------------------------------------

def cmd_rules(args: argparse.Namespace) -> int:
    from .policy.engine import load_policy, rule_ids

    policy = load_policy()
    provenance = policy.get("provenance", {})
    rows = []
    for rule_id in rule_ids(policy):
        entry = provenance.get(rule_id, {})
        rows.append({"rule_id": rule_id, "kind": entry.get("kind"),
                     "verified": entry.get("verified"), "source": entry.get("source"),
                     "clause": entry.get("clause"), "effective": entry.get("effective"),
                     "checked": entry.get("checked"), "todo": entry.get("todo"),
                     "before_effective": entry.get("before_effective")})
    lines = [f"{len(rows)} rules in policy.yaml. {UNSTABLE}"]
    for r in rows:
        mark = {True: "cited", False: "to transcribe"}.get(r["verified"], "")
        lines.append(f"  {r['rule_id']:<46}{r['kind'] or '?':<12}{mark}")
        if earlier := r["before_effective"]:
            lines.append(f"    in force from {r['effective']}; until then "
                         f"{earlier['clause'].split(';')[0]} of {earlier['source']}")
    _print(rows, args.json, "\n".join(lines))
    return 0


# -- demo -------------------------------------------------------------------------

def cmd_demo(args: argparse.Namespace) -> int:
    from pathlib import Path

    from .ingest.audit_report import BLOCKED_LABEL, write_audit
    from .ingest.import_file import ImportError_
    from .market import get_market
    from .models import Recoverability
    from .resources import data_path

    out = Path(args.out).resolve()
    if out.exists() and not args.force:
        print(f"recura: {out} already exists; use --force to replace it, or --out",
              file=sys.stderr)
        return 2
    try:
        report = write_audit(data_path("data", "samples", "example_failures.csv"), out,
                             major=True)
    except ImportError_ as exc:
        print(f"recura: {exc}", file=sys.stderr)
        return 2

    def count(buckets, label) -> int:
        return sum(b.events for b in buckets if b.label == label)

    data = {"sample_failures": report.events, "at_risk_paise": report.at_risk_minor,
            "customer_recoverable": count(report.recoverability,
                                          Recoverability.CUSTOMER_RECOVERABLE.value),
            "integration_bugs": count(report.recoverability,
                                      Recoverability.MERCHANT_CONFIG.value),
            "blocked_by_policy": count(report.actions, BLOCKED_LABEL),
            "unrecognised_codes": report.unrecognised_codes, "report": str(out)}
    _print(data, args.json, "\n".join((
        (f"Audited {report.events} made-up failed payments, "
         f"{get_market().money(report.at_risk_minor)} at risk:"),
        f"  {data['customer_recoverable']:>3}  the customer can fix",
        (f"  {data['integration_bugs']:>3}  the merchant's own integration bugs; "
         "no customer should hear about them"),
        f"  {data['blocked_by_policy']:>3}  first steps the contract refused",
        f"  {data['unrecognised_codes']:>3}  codes not recognised, and not guessed",
        "",
        f"Open the report: {out.as_uri()}",
        "Your own export:  recura audit charges.json --psp stripe",
        "Nothing was sent and no payment was moved.")))
    return 0


# -- audit, serve, mcp -------------------------------------------------------------

def cmd_audit(args: argparse.Namespace) -> int:
    from .ingest.audit_report import main as audit_main

    argv = ["--file", args.file]
    argv += ["--psp", args.psp] if args.psp else []
    argv += ["--major"] if args.major else []
    argv += ["--out", args.out] if args.out else []
    audit_main(argv)
    return 0


def cmd_contact_audit(args: argparse.Namespace) -> int:
    from .ingest.contact_audit import main as contact_audit_main

    argv = ["--file", args.file]
    argv += ["--db", args.db] if args.db else []
    argv += ["--out", args.out] if args.out else []
    argv += ["--csv-out", args.csv_out] if args.csv_out else []
    argv += ["--key-file", args.key_file] if args.key_file else []
    argv += ["--json"] if args.json else []
    return contact_audit_main(argv)


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print("recura serve needs the api extra: pip install 'recura[api]'", file=sys.stderr)
        return 2
    target = "api.gate:gate_app" if args.gate_only else "api.main:app"
    uvicorn.run(f"{__package__}.{target}", host=args.host, port=args.port)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve

    try:
        serve(db=args.db or os.getenv("RECURA_SHADOW_DB"))
    except ModuleNotFoundError as exc:
        # serve() imports the SDK when it starts. Only its absence is the extra's fault.
        if (exc.name or "").split(".")[0] != "mcp":
            raise
        print("recura mcp needs the mcp extra: pip install 'recura[mcp]'", file=sys.stderr)
        return 2
    return 0


def _check_log(url: str):
    from sqlalchemy import create_engine

    from .policy.check import PolicyCheckLog
    return PolicyCheckLog(create_engine(url, future=True))


def _receipt_tables(engine):
    from sqlalchemy import inspect

    from . import shadow
    from .ledger.store import ledger_entries
    from .policy.check import receipted_tables

    present = set(inspect(engine).get_table_names())
    tables = list(receipted_tables())
    if ledger_entries.name in present:
        tables.append(ledger_entries)
    tables.extend(t for t in shadow.metadata.tables.values() if t.name in present)
    return tuple(t for t in tables if t.name in present)


def _verify_database(engine, trusted_key):
    from . import shadow
    from .ledger import receipts
    from .policy.check import policy_receipt_owner, receipted_tables

    tables = _receipt_tables(engine)
    policy_names = {table.name for table in receipted_tables()}

    def owner(name, row):
        return (policy_receipt_owner(engine, name, row) if name in policy_names else
                shadow.chain_owner(name, row))
    return receipts.verify(engine, tables, owner, trusted_key)


def cmd_receipts(args: argparse.Namespace) -> int:
    from .ledger import receipts

    try:
        if args.receipts_command == "keygen":
            seed, public = receipts.keygen()
            _print({"private_key": seed, "public_key": public}, args.json,
                   f"RECURA_RECEIPT_KEY={seed}\npublic key: {public}\n"
                   "Keep the first secret. Publish the public key where your auditors "
                   "can find it.")
            return 0
        seed = os.getenv("RECURA_RECEIPT_KEY")
        if not seed:
            print("set RECURA_RECEIPT_KEY (recura receipts keygen makes one)", file=sys.stderr)
            return 2
        from sqlalchemy import create_engine
        engine = create_engine(args.db, future=True)
        receipts.install(engine)
        root = receipts.sign(engine, seed, _now(None))
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 2
    _print(root, args.json,
           f"signed {root['rows']:,} receipts in {root['chains']:,} chains\n"
           f"root  {root['root_hash']}\nkey   {root['public_key']}\n"
           "Publish the root somewhere you do not control to pin every row it covers.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from sqlalchemy import create_engine

    try:
        result = _verify_database(create_engine(args.db, future=True), args.public_key)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 2
    data = {"ok": result.ok, "rows": result.rows, "chains": result.chains,
            "signed_roots": result.roots, "unsigned_rows": result.unsigned_rows,
            "failures": result.failures}
    head = (f"{'OK' if result.ok else 'FAILED'}: {result.rows:,} receipts in "
            f"{result.chains:,} chains, {result.roots} signed roots, "
            f"{result.unsigned_rows:,} rows not yet under a signed root")
    lines = [head]
    lines += [f"  {f}" for f in result.failures]
    _print(data, args.json, "\n".join(lines))
    return 0 if result.ok else 5


# -- read-reply -------------------------------------------------------------------

def cmd_read_reply(args: argparse.Namespace) -> int:
    from .replies import read_reply

    if args.ref and not args.at:
        print("recura: --ref needs --at, the time the reply arrived, so a rerun proposes "
              "the same records", file=sys.stderr)
        return 2
    text = sys.stdin.read() if args.text == "-" else args.text
    try:
        reading = read_reply(text, customer_id=args.customer, event_id=args.event,
                             received_at=_now(args.at), ref=args.ref)
    except ValueError as exc:
        print(f"recura: {str(exc).splitlines()[0]}", file=sys.stderr)
        return 2
    lines = [f"found {f.intent}{' (negated)' if f.negated else ''}: {f.evidence!r}"
             + (f", due {f.due_at.isoformat()}" if f.due_at else "")
             for f in reading.findings]
    lines += [f"would record: POST {r.endpoint} {json.dumps(r.body)}"
              for r in reading.proposed]
    lines += [f"for review: {note}" for note in reading.for_review]
    if not reading.findings:
        lines.append("nothing found; a person may still want to read it")
    lines.append("Nothing was recorded or sent.")
    _print(reading.model_dump(mode="json"), args.json, "\n".join(lines))
    return 0


# -- lift -------------------------------------------------------------------------

def cmd_lift(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from sqlalchemy import create_engine

    from .lift import NoRecord, measure, render

    url = args.db or os.getenv("RECURA_SHADOW_DB")
    if not url:
        print("recura: lift needs --db or RECURA_SHADOW_DB", file=sys.stderr)
        return 2
    try:
        since = _now(args.since) if args.since else None
        lift = measure(create_engine(url, future=True), _now(args.at), since)
    except (ValueError, NoRecord) as exc:
        print(f"recura: {exc}", file=sys.stderr)
        return 2
    _print(asdict(lift), args.json, render(lift))
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="recura",
        description=("The open-source decision and compliance layer for failed payments. "
                     f"It never sends a message or moves money. {UNSTABLE}"))
    ap.add_argument("--version", action="version", version=f"recura {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, description=f"{help_} {UNSTABLE}")
        p.add_argument("--json", action="store_true", help="print JSON")
        return p

    p = add("demo", "Audit a bundled sample of made-up failures and write the report.")
    p.add_argument("--out", default="recura_demo.html", help="where to write the HTML")
    p.add_argument("--force", action="store_true", help="replace the file if it exists")
    p.set_defaults(fn=cmd_demo)

    p = add("classify", "Explain a gateway's failure code.")
    p.add_argument("--gateway", default="razorpay", help="razorpay, stripe, cashfree, ...")
    p.add_argument("--code", required=True, help="the gateway's code")
    p.add_argument("--reason", help="Razorpay's error reason, when it differs from the code")
    p.add_argument("--source", default="payment",
                   choices=["payment", "checkout", "mandate", "invoice"])
    p.add_argument("--failure-source", help="Razorpay's error source (customer, bank, ...)")
    p.set_defaults(fn=cmd_classify)

    p = add("check", "Put a proposed action to the contract. Exit 0 allowed, 3 cannot check, "
                     "4 blocked.")
    p.add_argument("--action", required=True,
                   help="NUDGE, RETRY_NOW, RETRY_SCHEDULED, SWITCH_METHOD, ESCALATE_HUMAN")
    p.add_argument("--amount", type=int, required=True, help="amount at risk, in paise")
    p.add_argument("--event", default="cli_event")
    p.add_argument("--customer", default="cli_customer")
    p.add_argument("--source", default="payment",
                   choices=["payment", "checkout", "mandate", "invoice"])
    p.add_argument("--reason", help="the failure's Razorpay reason")
    p.add_argument("--method", help="upi, card, emandate, ...")
    p.add_argument("--mandate", help="mandate id, for a mandate debit")
    p.add_argument("--sequence", type=int, help="the mandate's sequence number")
    p.add_argument("--channel", choices=["sms", "whatsapp", "email", "voice"])
    p.add_argument("--template", help="registered template id")
    p.add_argument("--scheduled", help="when it would happen (ISO time); default now")
    p.add_argument("--episode-started", help="when the failure happened (ISO time)")
    p.add_argument("--consent-request", action="store_true",
                   help="the nudge asks the customer for consent again")
    p.add_argument("--reserve-remaining", type=int, metavar="PAISE",
                   help="UPI Reserve Pay: what is left unused on the block the debit "
                        "draws on (can only add a refusal)")
    p.add_argument("--reserve-expires", metavar="TIME",
                   help="UPI Reserve Pay: when that block expires (ISO time)")
    p.add_argument("--reserve-revoked", action="store_true",
                   help="UPI Reserve Pay: the customer revoked that block")
    p.add_argument("--at", help="answer as of this time (ISO); default now")
    p.add_argument("--db", help="database URL holding operator records (RECURA_SHADOW_DB)")
    p.set_defaults(fn=cmd_check)

    p = add("read-reply", "Read a customer's reply and propose records. Records nothing.")
    p.add_argument("text", help="the reply as the customer sent it, or - to read stdin")
    p.add_argument("--customer", required=True)
    p.add_argument("--event", required=True, help="the episode's event id")
    p.add_argument("--ref", help="the message's id; proposed records get refs built on it "
                                 "(needs --at)")
    p.add_argument("--at", help="when the reply arrived (ISO time); default now")
    p.set_defaults(fn=cmd_read_reply)

    p = add("lift", "Recovery lift against the sender's measurement holdout.")
    p.add_argument("--db", help="database URL holding the check record (RECURA_SHADOW_DB)")
    p.add_argument("--since", help="count customers first enrolled at or after this time "
                                   "(ISO); arms and contamination still use all history")
    p.add_argument("--at", help="read the record as of this time (ISO); default now")
    p.set_defaults(fn=cmd_lift)

    rules = sub.add_parser("rules", help="The contract's rules.")
    rsub = rules.add_subparsers(dest="rules_command", required=True)
    p = rsub.add_parser("status", help="Every rule, its kind and its citation.")
    p.add_argument("--json", action="store_true", help="print JSON")
    p.set_defaults(fn=cmd_rules)

    p = sub.add_parser("audit", help="Write a recovery audit report for a failure export.")
    p.add_argument("file")
    p.add_argument("--psp", help="gateway profile for the export's columns and codes")
    p.add_argument("--major", action="store_true", help="amounts are in rupees, not paise")
    p.add_argument("--out", help="where to write the HTML")
    p.set_defaults(fn=cmd_audit)

    p = sub.add_parser("contact-audit", help="Audit a sender contact log against the contract.")
    p.add_argument("file")
    p.add_argument("--db", help="gate database; matches HMAC-pseudonymized customer ids")
    p.add_argument("--out", help="where to write the offline HTML report")
    p.add_argument("--csv-out", help="where to write the breaches CSV (defaults beside HTML)")
    p.add_argument("--key-file", help="file containing the deployment HMAC key")
    p.add_argument("--json", action="store_true", help="print a JSON summary")
    p.set_defaults(fn=cmd_contact_audit)

    p = sub.add_parser("serve", help="Run the webhook receiver and contract check.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--gate-only", action="store_true",
                   help="serve only the contract check, contacts, holds and records, "
                        "without loading the decision engine or shadow mode")
    p.set_defaults(fn=cmd_serve)

    receipts = sub.add_parser("receipts", help="Sign the record so it can be verified later.")
    resub = receipts.add_subparsers(dest="receipts_command", required=True)
    p = resub.add_parser("keygen", help="Make an Ed25519 signing key pair.")
    p.add_argument("--json", action="store_true", help="print JSON")
    p.set_defaults(fn=cmd_receipts)
    p = resub.add_parser("sign", help="Sign every chain head with RECURA_RECEIPT_KEY.")
    p.add_argument("--db", required=True, help="the contract check's database URL")
    p.add_argument("--json", action="store_true", help="print JSON")
    p.set_defaults(fn=cmd_receipts)

    p = add("verify", "Recompute every receipt, chain and signed root, offline. Exit 5 on "
                      "any failure.")
    p.add_argument("--db", required=True, help="the contract check's database URL")
    p.add_argument("--public-key", required=True,
                   help="the operator's Ed25519 public key (hex), kept outside the database; "
                        "any root not signed by it fails. Without it, whoever can rewrite "
                        "the database could also replace the key and re-sign.")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("mcp", help="Run the advisory MCP server on stdio.")
    p.add_argument("--db", help="database URL holding operator records")
    p.set_defaults(fn=cmd_mcp)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
