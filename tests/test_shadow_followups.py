"""Shadow episodes run their course in real time.

A shadow decision used to be made once, on arrival, and never revisited, so a merchant
saw the agent's first move and nothing of the episode the batch measures. Now every
decision schedules its next look, `tick()` takes whatever is due, and the episode ends
the way the loop's does: money arrived, the contract's horizon passed, or the agent ran
out of decisions.

Everything is driven by the injected clock, so a day of live traffic replays to the
same decisions under a virtual one.
"""

import json
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from src.agent import MAX_DECISIONS, Agent
from src.clock import VirtualClock
from src.ledger.store import Ledger, make_entry
from src.models import ActionResult
from src.shadow import SHADOW_ARM, ShadowRecorder
from tests.test_shadow import T0, failure

DAY = timedelta(days=1)


def make_recorder(url: str = "sqlite://") -> ShadowRecorder:
    return ShadowRecorder(Ledger(url=url), clock=VirtualClock(T0))


def decisions(recorder: ShadowRecorder, event_id: str = "pay_A") -> list[dict]:
    return recorder.ledger.for_event(event_id)


def test_a_failure_schedules_its_next_look_and_nothing_is_decided_early():
    recorder = make_recorder()
    recorder.record(failure())

    assert recorder.pending() == 1
    assert recorder.tick() == 0
    assert len(decisions(recorder)) == 1


def test_a_due_follow_up_is_decided_logged_and_still_not_executed():
    recorder = make_recorder()
    recorder.record(failure())

    recorder.clock.advance(days=2)
    assert recorder.tick() == 1

    rows = decisions(recorder)
    assert [r["sequence_number"] for r in rows] == [0, 1]
    assert json.loads(rows[1]["action_result"])["executed"] is False
    assert recorder.agent.executor.executed == []


def test_ticking_twice_at_the_same_moment_decides_once():
    recorder = make_recorder()
    recorder.record(failure())
    recorder.clock.advance(days=2)

    recorder.tick()
    recorder.tick()

    assert len(decisions(recorder)) == 2


def test_money_on_the_same_order_ends_the_episode_before_the_next_look():
    recorder = make_recorder()
    recorder.record(failure(), keys=("pay_A", "order_X"))
    recorder.stop(("pay_B", "order_X"), "payment_captured", T0 + timedelta(hours=3))

    recorder.clock.advance(days=2)

    assert recorder.tick() == 0
    assert len(decisions(recorder)) == 1
    assert recorder.pending() == 0


def test_a_payment_from_before_the_failure_does_not_end_it():
    recorder = make_recorder()
    recorder.record(failure(), keys=("pay_A", "sub_X"))
    recorder.stop(("sub_X",), "subscription_charged", T0 - DAY)

    recorder.clock.advance(days=2)

    assert recorder.tick() == 1


def test_an_episode_never_gets_more_decisions_than_the_loop_allows():
    recorder = make_recorder()
    recorder.record(failure())

    for _ in range(30):
        recorder.clock.advance(hours=12)
        recorder.tick()

    assert len(decisions(recorder)) <= MAX_DECISIONS
    assert recorder.pending() == 0


def test_nothing_is_decided_once_the_contracts_horizon_has_passed():
    recorder = make_recorder()
    recorder.record(failure())

    recorder.clock.advance(days=40)

    assert recorder.tick() == 0
    assert len(decisions(recorder)) == 1
    assert recorder.pending() == 0


def test_a_restarted_process_picks_up_the_looks_that_were_scheduled(tmp_path):
    url = f"sqlite:///{tmp_path / 'shadow.db'}"
    make_recorder(url).record(failure())

    restarted = make_recorder(url)
    restarted.clock.advance(days=2)

    assert restarted.tick() == 1
    assert len(decisions(restarted)) == 2


def test_the_same_traffic_on_the_same_clock_replays_to_the_same_decisions():
    def run() -> list[str]:
        recorder = make_recorder()
        recorder.record(failure("pay_A"))
        recorder.record(failure("pay_B", reason="bank_technical_error"))
        for _ in range(10):
            recorder.clock.advance(hours=18)
            recorder.tick()
        return [json.loads(r["decision"])["action"]
                for event_id in ("pay_A", "pay_B") for r in decisions(recorder, event_id)]

    assert run() == run()


def run_for(recorder: ShadowRecorder, days: int) -> list[tuple[str, list[str]]]:
    for _ in range(days * 2):
        recorder.clock.advance(hours=12)
        recorder.tick()
    return [(json.loads(r["decision"])["action"],
             [b["rule_id"] for b in json.loads(r["policy_verdict"])["rules_blocked"]])
            for r in decisions(recorder)]


def test_a_second_escalation_inside_the_contact_gap_is_refused():
    """The second look must see the contact the first one would have made. Otherwise
    shadow mode reports a second contact six hours after the first as allowed."""
    recorder = make_recorder()
    recorder.record(failure(amount=6_000_000, reason="payment_timed_out"))

    steps = run_for(recorder, days=6)

    assert steps[0] == ("ESCALATE_HUMAN", [])
    assert steps[1] == ("ESCALATE_HUMAN", ["contact.min_hours_between"])


def test_retries_made_on_earlier_looks_count_against_the_episodes_cap():
    recorder = make_recorder()
    recorder.record(failure(reason="payment_timed_out"))

    steps = run_for(recorder, days=6)

    assert [blocked for _, blocked in steps[:3]] == [[], [], []]
    assert "retry.max_attempts_per_episode" in steps[3][1]


# -- the server ticks by itself only when asked to ----------------------------------


def _count_ticks(monkeypatch, tmp_path, tick_seconds: str | None) -> list[int]:
    import src.api.main as api

    calls: list[int] = []
    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'tick.db'}")
    if tick_seconds is None:
        monkeypatch.delenv(api.TICK_ENV, raising=False)
    else:
        monkeypatch.setenv(api.TICK_ENV, tick_seconds)
    monkeypatch.setattr(ShadowRecorder, "tick", lambda self: calls.append(1) or 0)
    api._recorder_for.cache_clear()
    with TestClient(api.app) as client:
        client.get("/health")
        deadline = time.monotonic() + 2
        while tick_seconds and not calls and time.monotonic() < deadline:
            time.sleep(0.01)
    api._recorder_for.cache_clear()
    return calls


def test_the_server_takes_due_follow_ups_when_a_tick_interval_is_set(monkeypatch, tmp_path):
    assert _count_ticks(monkeypatch, tmp_path, "0.01")


def test_the_server_does_not_tick_unless_asked(monkeypatch, tmp_path):
    assert not _count_ticks(monkeypatch, tmp_path, None)


# -- what the review of the first version found -------------------------------------


def test_the_follow_up_table_refuses_updates_and_deletes():
    recorder = make_recorder()
    recorder.record(failure())

    for statement in ("UPDATE shadow_follow_ups SET due_at = 'x'",
                      "DELETE FROM shadow_follow_ups"):
        with pytest.raises(DBAPIError), recorder.ledger.engine.begin() as conn:
            conn.execute(text(statement))
    assert recorder.pending() == 1


def test_a_failure_delivered_again_is_decided_with_the_episode_so_far():
    """Each delivery used to be decided as if it were the first: retries made on earlier
    deliveries were forgotten and the episode could pass the loop's five decisions."""
    recorder = make_recorder()

    for n in range(7):
        recorder.record(failure(reason="payment_timed_out"), receipt_id=f"evt_{n}")

    steps = [json.loads(r["policy_verdict"]) for r in decisions(recorder)]
    assert len(steps) == MAX_DECISIONS
    assert "retry.max_attempts_per_episode" in [b["rule_id"]
                                                for b in steps[3]["rules_blocked"]]


def test_a_stop_stamped_in_the_future_does_not_end_the_episode_early():
    recorder = make_recorder()
    recorder.record(failure(), keys=("pay_A", "order_X"))
    recorder.stop(("order_X",), "payment_captured", T0 + timedelta(days=30))

    recorder.clock.advance(days=2)

    assert recorder.tick() == 1


def test_an_episode_decided_before_follow_ups_existed_gets_its_next_look(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    ledger = Ledger(url=url)
    event = failure()
    decision, verdict = Agent.for_preview().preview(event, T0)
    ledger.append(make_entry(
        entry_id="old_0", event_id="pay_A", arm=SHADOW_ARM, sequence_number=0,
        observed_state=event, decision=decision, policy_verdict=verdict,
        action_result=ActionResult(executed=False, action=decision.action), clock_time=T0))

    upgraded = ShadowRecorder(Ledger(url=url), clock=VirtualClock(T0))
    upgraded.clock.advance(days=2)

    assert upgraded.tick() == 1


def test_the_horizon_is_counted_in_whole_days_as_the_contract_counts_it():
    """episode.max_days blocks once an episode is MORE than 21 whole days old, so day 21
    is still inside it. Shadow mode stops looking exactly where the loop would."""
    recorder = make_recorder()
    event = failure()

    assert not recorder._closed(event, 1, T0 + timedelta(days=21, hours=23), ())
    assert recorder._closed(event, 1, T0 + timedelta(days=22), ())


def test_a_failed_database_setup_does_not_stop_the_servers_tick(monkeypatch, tmp_path):
    import src.api.main as api

    attempts: list[int] = []

    def flaky_recorder():
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setenv(api.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'flaky.db'}")
    monkeypatch.setenv(api.TICK_ENV, "0.01")
    monkeypatch.setattr(api, "shadow_recorder", flaky_recorder)
    with TestClient(api.app):
        deadline = time.monotonic() + 2
        while len(attempts) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)

    assert len(attempts) >= 2
