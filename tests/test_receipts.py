"""Tamper-evident receipts (src/ledger/receipts.py).

Triggers stop edits through the application; a database administrator can drop them.
These tests do exactly that, change the record in every way that matters, and check that
`recura verify` finds each change and says where.
"""

import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text

from src.cli import main
from src.ledger import receipts
from src.policy.check import ConfirmedContact, PolicyCheckLog, check, verify_receipts
from src.policy.records import ConsentRecord, OptOutRecord
from tests.test_contact_holds import NOW, proposal

pytest.importorskip("cryptography")


@pytest.fixture
def db(tmp_path):
    return f"sqlite:///{tmp_path / 'receipts.db'}"


@pytest.fixture
def log(db):
    log = PolicyCheckLog(create_engine(db, future=True))
    for who in ("cust_1", "cust_2"):
        log.records.consent(ConsentRecord(customer_id=who, channel="sms", status="given",
                                          at=NOW - timedelta(days=9)), NOW)
    first = check(proposal(), NOW, log)                       # a check and its hold
    log.confirm(ConfirmedContact(event_id="pay_1", customer_id="cust_1", channel="sms",
                                 contacted_at=NOW, check_id=first.check_id), NOW)
    second = check(proposal(customer_id="cust_2"), NOW, log)
    log.release(second.check_id, NOW + timedelta(minutes=1))
    log.records.opt_out(OptOutRecord(customer_id="cust_2", at=NOW), NOW + timedelta(minutes=2))
    return log


def untriggered(log, sql):
    """What a database administrator can do: drop the triggers, change the row."""
    with log.engine.begin() as conn:
        names = [r[0] for r in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"))]
        for name in names:
            conn.execute(text(f"DROP TRIGGER {name}"))
        conn.execute(text(sql))


def test_an_untouched_record_verifies(log):
    result = verify_receipts(log)
    assert result.ok, result.failures
    assert result.rows == 9 and result.chains == 2
    assert result.unsigned_rows == 9


def test_receipts_hold_hashes_only(log):
    with log.engine.begin() as conn:
        dump = json.dumps([dict(r) for r in conn.execute(
            receipts.receipts.select()).mappings()])
    assert "cust_1" not in dump and "pay_1" not in dump.replace("policy_", "")


def test_an_edited_row_is_found(log):
    untriggered(log, "UPDATE policy_checks SET allowed = 1 - allowed "
                     "WHERE customer_id = 'cust_2'")
    failures = verify_receipts(log).failures
    assert any("policy_checks" in f and "changed after it was written" in f for f in failures)


def test_a_deleted_row_is_found(log):
    untriggered(log, "DELETE FROM policy_contacts")
    assert any("the row is gone" in f for f in verify_receipts(log).failures)


def test_a_row_inserted_without_a_receipt_is_found(log):
    untriggered(log, "INSERT INTO opt_out_records (record_id, customer_id, at, recorded_at) "
                     "VALUES ('forged', 'cust_1', '2026-03-01T00:00:00+00:00', "
                     "'2026-03-01T00:00:00+00:00')")
    assert any("forged" in f and "no receipt" in f for f in verify_receipts(log).failures)


def test_a_rewritten_receipt_breaks_the_chain(log):
    # Always a different first digit: the ids are random, so a hash can already start with 0.
    untriggered(log, "UPDATE receipts SET row_hash = CASE substr(row_hash, 1, 1) "
                     "WHEN '0' THEN '1' ELSE '0' END || substr(row_hash, 2) WHERE seq = 2")
    assert not verify_receipts(log).ok


def test_a_dropped_receipt_leaves_a_gap(log):
    untriggered(log, "DELETE FROM receipts WHERE seq = 2")
    failures = verify_receipts(log).failures
    assert any("a receipt is missing" in f for f in failures)


def test_a_signed_root_pins_the_rows_it_covers(log):
    seed, public = receipts.keygen()
    root = receipts.sign(log.engine, seed, NOW)
    assert root["rows"] == 9
    result = verify_receipts(log, public)
    assert result.ok and result.roots == 1 and result.unsigned_rows == 0

    # Rewrite a row AND its whole chain consistently: only the signed root can tell.
    untriggered(log, "UPDATE policy_hold_releases SET reason = 'edited'")
    _rechain(log)
    failures = verify_receipts(log, public).failures
    assert failures and all("root" in f for f in failures), failures


def test_a_root_signed_by_another_key_fails_against_the_trusted_one(log):
    seed, _ = receipts.keygen()
    _, trusted = receipts.keygen()
    receipts.sign(log.engine, seed, NOW)
    assert any("other than the trusted" in f for f in verify_receipts(log, trusted).failures)


def test_the_cli_signs_and_verifies(log, db, monkeypatch, capsys):
    seed, public = receipts.keygen()
    monkeypatch.setenv("RECURA_RECEIPT_KEY", seed)
    assert main(["receipts", "sign", "--db", db, "--json"]) == 0
    signed = json.loads(capsys.readouterr().out)
    assert main(["verify", "--db", db, "--public-key", public, "--json"]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["ok"] and verified["signed_roots"] == 1 and signed["rows"] == 9
    untriggered(log, "DELETE FROM policy_holds")
    assert main(["verify", "--db", db, "--public-key", public]) == 5


def test_the_cli_will_not_verify_without_a_trusted_key(db):
    # A key read from the database proves nothing to someone who can rewrite it.
    with pytest.raises(SystemExit) as exc:
        main(["verify", "--db", db])
    assert exc.value.code == 2


def _rechain(log):
    """Recompute every receipt from the rows as they now stand, as a careful forger would."""
    from src.policy.check import receipted_tables

    tables = {t.name: t for t in receipted_tables()}
    with log.engine.begin() as conn:
        rows = conn.execute(text("SELECT chain, seq, source_table, source_id FROM receipts "
                                 "ORDER BY chain, seq")).all()
        prev = {}
        for chain, seq, name, source_id in rows:
            table = tables[name]
            pk = next(iter(table.primary_key.columns)).name
            row = dict(conn.execute(table.select().where(table.c[pk] == source_id))
                       .mappings().one())
            digest = receipts.row_hash(table, row)
            chained = receipts.link(prev.get(chain, receipts.GENESIS), digest)
            conn.execute(text("UPDATE receipts SET row_hash = :d, chain_hash = :c "
                              "WHERE chain = :ch AND seq = :s"),
                         {"d": digest, "c": chained, "ch": chain, "s": seq})
            prev[chain] = bytes.fromhex(chained)
