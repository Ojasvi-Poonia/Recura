"""Integration checks for database triggers and cross-worker customer serialization."""
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from src.clock import IST
from src.ledger.store import make_append_only
from src.policy.check import PolicyCheckLog, ProposedAction, check, policy_contacts
from src.policy.check import metadata as gate_metadata
from src.policy.engine import load_policy
from src.policy.records import ConsentRecord
from src.policy.records import metadata as records_metadata

NOW = datetime(2026, 3, 10, 11, 0, tzinfo=IST)

POSTGRES = os.getenv("RECURA_TEST_POSTGRES_URL")
MYSQL = os.getenv("RECURA_TEST_MYSQL_URL")
pytestmark = pytest.mark.skipif(not (POSTGRES or MYSQL), reason="database URL not configured")


@pytest.fixture(params=[pytest.param("postgres", marks=pytest.mark.skipif(
    not POSTGRES, reason="RECURA_TEST_POSTGRES_URL unset")),
    pytest.param("mysql", marks=pytest.mark.skipif(
        not MYSQL, reason="RECURA_TEST_MYSQL_URL unset"))])
def engine(request):
    url = POSTGRES if request.param == "postgres" else MYSQL
    db = create_engine(url, pool_size=12, max_overflow=0)
    yield db
    gate_metadata.drop_all(db)
    records_metadata.drop_all(db)
    db.dispose()


def test_gate_tables_refuse_update_and_delete(engine):
    log = PolicyCheckLog(engine)
    assert "customer_locks" in gate_metadata.tables
    log.records.consent(ConsentRecord(customer_id="trig_1", channel="sms", status="given",
                                      at=NOW - timedelta(days=30)), NOW)
    # A second install is a no-op, never an error.
    for name in (*gate_metadata.tables, *records_metadata.tables):
        make_append_only(engine, name)
    for name in records_metadata.tables:
        with engine.connect() as conn:
            if conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar() == 0:
                continue
        for stmt in (f"UPDATE {name} SET customer_id = 'edited'", f"DELETE FROM {name}"):
            with pytest.raises(DBAPIError, match="append-only"), engine.begin() as conn:
                conn.execute(text(stmt))


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_customer_checks_have_exactly_one_allow(engine, existing):
    customer = "race_" + uuid4().hex[:20]
    log = PolicyCheckLog(engine)
    policy = deepcopy(load_policy())
    policy["contact"]["max_per_customer_per_7d"] = 2
    log.records.consent(ConsentRecord(customer_id=customer, channel="sms", status="given",
                                      at=NOW - timedelta(days=30)), NOW)
    if existing:
        with engine.begin() as conn:
            conn.execute(policy_contacts.insert().values(
                contact_id=uuid4().hex, customer_id=customer, event_id="prior",
                channel="sms", contacted_at=(NOW - timedelta(days=1)).isoformat(),
                recorded_at=NOW.isoformat(), check_id=None, contact_ref=None))
    def run(i):
        p = ProposedAction.model_validate({
            "event_id": f"evt_{i}", "customer_id": customer, "action": "NUDGE",
            "amount_paise": 100, "episode_started_at": (NOW-timedelta(hours=1)).isoformat(),
            "failure_reason": "insufficient_funds", "channel": "sms",
            "template_id": "tpl_funds_01", "customer": {"consented_channels": ["sms"]}})
        return check(p, NOW, log, policy=policy).allowed
    with ThreadPoolExecutor(max_workers=8) as pool:
        allowed = list(pool.map(run, range(8)))
    assert sum(allowed) == 1

