from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

import src.api.main as api
from src.agent import Agent
from src.assignment import assign_arm
from src.clock import VirtualClock
from src.ledger.store import Ledger, make_entry
from src.models import ActionResult
from src.policy.engine import load_policy
from src.shadow import SHADOW_ARM, ShadowRecorder, main
from tests.test_shadow import API_KEY, SECRET, T0, failure, hook, post

EPISODE_URL = "/shadow/episodes/pay_A"
AUTH = {"Authorization": f"Bearer {API_KEY}"}


@pytest.fixture
def recorder():
    return ShadowRecorder(Ledger(url="sqlite://"), clock=VirtualClock(T0))


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(api.WEBHOOK_SECRET_ENV, SECRET)
    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'api_shadow.db'}")
    monkeypatch.setenv(api.API_KEY_ENV, API_KEY)
    api._recorder_for.cache_clear()
    yield TestClient(api.app)
    api._recorder_for.cache_clear()


def test_an_unknown_event_has_no_episode(recorder):
    assert recorder.episode("pay_unknown") is None


def test_an_unknown_event_returns_404_without_creating_a_database(client, tmp_path):
    response = client.get("/shadow/episodes/pay_unknown", headers=AUTH)

    assert response.status_code == 404
    assert not (tmp_path / "api_shadow.db").exists()


def test_the_episode_shows_both_decisions_in_order(recorder):
    event = failure()
    first, verdict = recorder.record(event)
    later = recorder.clock.advance(days=2)
    assert recorder.tick() == 1

    episode = recorder.episode(event.event_id)

    assert episode is not None
    assert episode.event_id == event.event_id
    assert episode.customer_id == event.customer_id
    assert episode.amount_minor == event.amount_paise
    assert episode.currency == event.currency
    assert episode.reason == event.razorpay_error.reason
    assert episode.method == event.method
    assert episode.opened_at == event.observed_at
    assert episode.arm == assign_arm(event.customer_id)
    assert [d.sequence for d in episode.decisions] == [0, 1]
    assert [d.decided_at for d in episode.decisions] == [T0, later]
    assert all(d.considered and d.executed is False for d in episode.decisions)
    step = episode.decisions[0]
    assert step.action == first.action
    assert step.allowed == verdict.allowed
    assert step.rationale == first.rationale
    assert step.expected_value_minor == first.expected_value_paise
    assert [(c.action, c.expected_value_minor) for c in step.considered] == [
        (c.action, c.expected_value_paise) for c in first.considered
    ]


def test_the_earliest_stop_on_any_key_sets_the_outcome(recorder):
    recorder.record(failure(), keys=("order_X",))
    captured_at = T0 + timedelta(hours=3)
    recorder.stop(("pay_A",), "order_cancelled", T0 + timedelta(hours=4))
    recorder.stop(("pay_B", "order_X"), "payment_captured", captured_at)
    recorder.stop(("order_X",), "payment_captured", T0 - timedelta(hours=1))
    recorder.clock.advance(days=1)

    episode = recorder.episode("pay_A")

    assert episode.outcome.reason == "payment_captured"
    assert episode.outcome.occurred_at == captured_at
    assert episode.next_look_at is None


def test_an_open_episode_shows_the_due_time_of_its_next_look(recorder):
    decision, verdict = recorder.record(failure())
    due = recorder.agent.next_look(decision, verdict, T0)

    episode = recorder.episode("pay_A")

    assert episode.outcome is None
    assert episode.next_look_at == due


def test_a_stop_at_the_moment_of_failure_is_its_outcome(recorder):
    recorder.record(failure())
    recorder.stop(("pay_A",), "payment_captured", T0)

    episode = recorder.episode("pay_A")

    assert episode.outcome.occurred_at == T0
    assert episode.next_look_at is None


def test_a_stop_the_clock_has_not_reached_is_not_yet_an_outcome(recorder):
    decision, verdict = recorder.record(failure())
    recorder.stop(("pay_A",), "payment_captured", T0 + timedelta(days=3))

    episode = recorder.episode("pay_A")

    assert episode.outcome is None
    assert episode.next_look_at == recorder.agent.next_look(decision, verdict, T0)


def test_an_episode_past_its_horizon_has_no_next_look(recorder):
    recorder.record(failure())
    recorder.clock.advance(days=load_policy()["episode"]["max_days"] + 1)

    episode = recorder.episode("pay_A")

    assert episode.outcome is None
    assert episode.next_look_at is None


def test_the_next_look_is_shown_in_the_failure_s_own_timezone(recorder):
    recorder.record(failure())

    episode = recorder.episode("pay_A")

    assert episode.next_look_at.utcoffset() == episode.opened_at.utcoffset()


def test_reading_an_episode_writes_nothing(recorder):
    recorder.record(failure(), keys=("order_X",))
    recorder.stop(("order_X",), "payment_captured", T0 + timedelta(hours=1))
    engine = recorder.ledger.engine

    def counts():
        with engine.connect() as conn:
            return {name: conn.exec_driver_sql(f"SELECT COUNT(*) FROM {name}").scalar()
                    for name in inspect(conn).get_table_names()}

    before = counts()
    recorder.episode("pay_A")
    recorder.episode("pay_unknown")

    assert counts() == before


def test_a_blocked_decision_shows_the_rule_and_its_reason(recorder):
    recorder.record(failure("pay_0", customer_id="cust_shared", amount=9_000_000))
    _, verdict = recorder.record(failure(customer_id="cust_shared", amount=9_000_000))

    step, = recorder.episode("pay_A").decisions

    assert step.allowed is False
    assert [rule.rule_id for rule in step.rules_blocked] == ["contact.min_hours_between"]
    assert step.rules_blocked[0].reason == verdict.rules_blocked[0].reason
    assert step.rules_blocked[0].reason


def test_the_endpoint_reads_a_recorded_failure_and_its_outcome(client):
    opened_at = 1773120000
    captured_at = opened_at + 3600
    assert post(client, hook(created=opened_at), "evt_failure").status_code == 200
    assert post(client, hook("payment.captured", payment_id="pay_B",
                             envelope_created=captured_at), "evt_stop").status_code == 200

    response = client.get(EPISODE_URL, headers=AUTH)

    assert response.status_code == 200
    episode = response.json()
    assert episode["event_id"] == "pay_A"
    assert episode["amount_minor"] == 249900
    assert datetime.fromisoformat(episode["opened_at"]).timestamp() == opened_at
    assert episode["outcome"]["reason"] == "payment_captured"
    assert datetime.fromisoformat(episode["outcome"]["occurred_at"]).timestamp() == captured_at
    assert episode["next_look_at"] is None
    assert episode["decisions"][0]["considered"]
    assert episode["decisions"][0]["executed"] is False


def test_the_endpoint_refuses_requests_without_a_valid_api_key(client):
    assert client.get(EPISODE_URL).status_code == 401
    assert client.get(EPISODE_URL, headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_the_endpoint_says_when_shadow_mode_is_off(client, monkeypatch):
    monkeypatch.delenv(api.SHADOW_DB_ENV)

    response = client.get(EPISODE_URL, headers=AUTH)

    assert response.status_code == 503
    assert api.SHADOW_DB_ENV in response.json()["detail"]


def test_the_endpoint_rejects_an_oversized_event_id(client):
    event_id = "e" * (api.MAX_ID_LENGTH + 1)

    response = client.get(f"/shadow/episodes/{event_id}", headers=AUTH)

    assert response.status_code == 422


def test_the_cli_reads_an_older_ledger_without_initializing_it(tmp_path, monkeypatch, capsys):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    ledger = Ledger(url=url)
    event = failure(reason=None)
    decision, verdict = Agent.for_preview().preview(event, T0)
    ledger.append(make_entry(
        entry_id="old_0", event_id=event.event_id, arm=SHADOW_ARM, sequence_number=0,
        observed_state=event, decision=decision, policy_verdict=verdict,
        action_result=ActionResult(executed=False, action=decision.action), clock_time=T0))
    monkeypatch.setattr("sys.argv", ["shadow", "--db", url, "--episode", event.event_id])

    main()

    report = capsys.readouterr().out
    assert event.event_id in report
    assert decision.rationale in report
    assert "executed false" in report
    assert "considered" in report
    assert inspect(ledger.engine).get_table_names() == ["ledger_entries"]
