import json
from datetime import datetime

from sqlalchemy import text

from src.cli import _verify_database
from src.clock import IST, VirtualClock
from src.ledger import receipts
from src.ledger.store import Ledger
from src.shadow import ShadowRecorder, chain_owner
from src.shadow import metadata as shadow_metadata
from tests.test_shadow import failure

NOW = datetime(2026, 3, 10, 11, 0, tzinfo=IST)


def setup_db(tmp_path):
    url = f"sqlite:///{tmp_path / 'shadow.db'}"
    recorder = ShadowRecorder(Ledger(url=url), clock=VirtualClock(NOW))
    recorder.record(failure(event_id="shadow_A", customer_id="customer_A"),
                    keys=("order_A",), receipt_id="delivery_A")
    recorder.stop(("order_A",), "paid", NOW)
    engine = recorder.ledger.engine
    receipts.install(engine)
    return url, engine


def test_clean_shadow_run_verifies_and_receipts_store_hashes_only(tmp_path):
    _, engine = setup_db(tmp_path)
    seed, public = receipts.keygen()
    receipts.sign(engine, seed, NOW)
    result = _verify_database(engine, public)
    assert result.ok and result.rows >= 4
    with engine.connect() as conn:
        records = [tuple(r) for r in conn.execute(text(
            "select source_table, source_id, row_hash, chain_hash from receipts"))]
    assert {r[0] for r in records} >= {
        "ledger_entries", "shadow_assignments", "shadow_episode_keys", "shadow_follow_ups"
    }
    assert all(len(r[2]) == 64 and len(r[3]) == 64 for r in records)
    assert "customer_A" not in json.dumps(records)


def test_stop_before_failure_keeps_row_derived_owner_and_verifies(tmp_path):
    url = f"sqlite:///{tmp_path / 'out_of_order.db'}"
    recorder = ShadowRecorder(Ledger(url=url), clock=VirtualClock(NOW))
    recorder.stop(("order_A",), "paid", NOW)
    recorder.record(failure(event_id="shadow_A", customer_id="customer_A"),
                    keys=("order_A",))
    engine = recorder.ledger.engine
    seed, public = receipts.keygen()
    receipts.sign(engine, seed, NOW)
    result = _verify_database(engine, public)
    assert result.ok, result.failures


def test_shadow_receipts_use_the_shared_row_owner_for_every_table(tmp_path):
    _, engine = setup_db(tmp_path)

    for table in shadow_metadata.tables.values():
        with engine.connect() as conn:
            rows = conn.execute(table.select()).mappings().all()
            for row in rows:
                row = dict(row)
                receipt = conn.execute(text(
                    "select chain from receipts where source_table=:table and source_id=:id"),
                    {"table": table.name,
                     "id": receipts.source_id(table, row)}).scalar_one()
                assert receipt == receipts.chain_of(chain_owner(table.name, row))
    assert not hasattr(ShadowRecorder, "_shadow_owner")


def test_edited_dropped_and_reordered_shadow_rows_fail_with_position(tmp_path):
    for operation in ("edit", "drop", "reorder"):
        case_dir = tmp_path / operation
        case_dir.mkdir()
        _, engine = setup_db(case_dir)
        with engine.begin() as conn:
            conn.execute(text("drop trigger ledger_no_update"))
            conn.execute(text("drop trigger ledger_no_delete"))
            conn.execute(text("drop trigger receipts_no_update"))
            conn.execute(text("drop trigger receipts_no_delete"))
            if operation == "edit":
                conn.execute(text("update ledger_entries set decision='{}'"))
            elif operation == "drop":
                conn.execute(text("delete from ledger_entries"))
            else:
                conn.execute(text(
                    "update ledger_entries set sequence_number=sequence_number+10"))
        result = _verify_database(engine, None)
        assert not result.ok
        assert any("seq" in failure or "ledger_entries" in failure for failure in result.failures)


def test_rechained_shadow_edit_is_caught_by_signed_root(tmp_path):
    _, engine = setup_db(tmp_path)
    seed, public = receipts.keygen()
    receipts.sign(engine, seed, NOW)
    with engine.begin() as conn:
        conn.execute(text("drop trigger ledger_no_update"))
        conn.execute(text("drop trigger receipts_no_update"))
        conn.execute(text("update ledger_entries set decision='{}'"))
        row = conn.execute(text("select * from ledger_entries")).mappings().first()
        from src.ledger.store import ledger_entries
        digest = receipts.row_hash(ledger_entries, dict(row))
        conn.execute(text(
            "update receipts set row_hash=:digest where source_table='ledger_entries'"),
            {"digest": digest})
        # Rewrite this chain from the edited row onward, preserving a valid unsigned chain.
        rows = conn.execute(text(
            "select chain, seq, row_hash from receipts where chain=(select chain from receipts "
            "where source_table='ledger_entries' limit 1) order by seq")).all()
        prev = receipts.GENESIS
        for chain, seq, row_hash in rows:
            link = receipts.link(prev, row_hash)
            conn.execute(text(
                "update receipts set chain_hash=:link where chain=:chain and seq=:seq"),
                {"link": link, "chain": chain, "seq": seq})
            prev = bytes.fromhex(link)
    result = _verify_database(engine, public)
    assert not result.ok
    assert any("no longer matches what was signed" in failure for failure in result.failures)


def test_a_long_composite_key_fits_the_receipt_column():
    from sqlalchemy import Column, MetaData, String, Table

    from src.ledger import receipts as rc
    t = Table("pair", MetaData(), Column("a", String(200), primary_key=True),
              Column("b", String(200), primary_key=True))
    ident = rc.source_id(t, {"a": "x" * 200, "b": "y" * 200})
    assert len(ident) == 64 and "x" not in ident
    assert ident == rc.source_id(t, {"b": "y" * 200, "a": "x" * 200})
