"""The sender's measurement holdout (src/holdout.py) and `recura lift` (src/lift.py)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine

from src.assignment import HOLDOUT, TREATMENT, AssignmentSalt, assign_arm
from src.cli import main
from src.holdout import HOLDOUT_RULE, Holdout, holdout_from_env
from src.lift import measure, render
from src.models import ActionType
from src.policy.check import ConfirmedContact, PolicyCheckLog, check
from src.policy.records import ConsentRecord, EpisodeEventRecord
from tests.test_operator_records import AUTH, NOW, client, nudge  # noqa: F401

SALT = AssignmentSalt.of("a-private-test-salt")
HALF = Holdout(fraction=0.5, salt=SALT)


def customers(arm: str, n: int, start: int = 0) -> list[str]:
    found, i = [], start
    while len(found) < n:
        who = f"cus_{i}"
        if assign_arm(who, 0.5, SALT.value) == arm:
            found.append(who)
        i += 1
    return found


def proposal(who: str, event: str = "pay_1", **kw):
    return nudge(**kw).model_copy(update={"customer_id": who, "event_id": event})


def consented(log: PolicyCheckLog, who: str) -> None:
    log.records.consent(ConsentRecord(customer_id=who, channel="sms", status="given",
                                      at=NOW - timedelta(days=10)), NOW)


@pytest.fixture
def log():
    return PolicyCheckLog(create_engine("sqlite://", future=True))


# -- configuration ----------------------------------------------------------------------

def test_the_holdout_is_off_unless_configured():
    assert holdout_from_env({}) is None


@pytest.mark.parametrize("fraction", ["0", "0.6", "-0.1", "half"])
def test_a_bad_fraction_is_refused(fraction):
    with pytest.raises(ValueError):
        holdout_from_env({"RECURA_HOLDOUT_FRACTION": fraction,
                          "RECURA_ASSIGNMENT_SALT": "private"})


def test_the_public_salt_is_refused():
    with pytest.raises(ValueError, match="private salt"):
        holdout_from_env({"RECURA_HOLDOUT_FRACTION": "0.1"})


def test_a_configured_holdout_reads_the_salt():
    holdout = holdout_from_env({"RECURA_HOLDOUT_FRACTION": "0.2",
                                "RECURA_ASSIGNMENT_SALT": "private",
                                "RECURA_ASSIGNMENT_SALT_VERSION": "v7"})
    assert holdout.fraction == 0.2 and holdout.salt.version == "v7"
    assert "private" not in repr(holdout)


# -- the check --------------------------------------------------------------------------

def test_a_held_out_customer_is_held_out_and_the_arm_recorded(log):
    (held,) = customers(HOLDOUT, 1)
    consented(log, held)
    result = check(proposal(held), NOW, log, holdout=HALF)
    assert not result.allowed
    assert [b.rule_id for b in result.blocked_by] == [HOLDOUT_RULE]
    assert result.send_at is None and result.required_action is None
    assert result.history.holdout.arm == HOLDOUT
    assert "a-private-test-salt" not in result.model_dump_json()
    # No slot is held: the next check for the same customer sees no pending contact.
    assert check(proposal(held), NOW, log, holdout=HALF).history.held_contacts == 0


def test_a_treated_customer_is_answered_by_the_contract(log):
    (treated,) = customers(TREATMENT, 1)
    consented(log, treated)
    result = check(proposal(treated), NOW, log, holdout=HALF)
    assert result.allowed and result.history.holdout.arm == TREATMENT


def test_a_contract_refusal_stays_the_contracts_refusal(log):
    (held,) = customers(HOLDOUT, 1)                    # no consent on record
    result = check(proposal(held), NOW, log, holdout=HALF)
    assert not result.allowed
    assert HOLDOUT_RULE not in {b.rule_id for b in result.blocked_by}


def test_a_consent_request_is_never_held_back(log):
    (held,) = customers(HOLDOUT, 1)
    asking = proposal(held).model_copy(update={"purpose": "consent_request"})
    without = check(asking, NOW, None)
    with_holdout = check(asking, NOW, None, holdout=HALF)
    assert with_holdout.allowed == without.allowed
    assert HOLDOUT_RULE not in {b.rule_id for b in with_holdout.blocked_by}


@pytest.mark.parametrize("customer", [
    {}, {"consented_channels": []}, {"opted_out": True}, {"paid": True},
    {"disputed": True}, {"contacts_last_7d": 9}])
def test_the_holdout_never_turns_a_refusal_into_an_allowance(customer):
    outcomes = set()
    for i, who in enumerate(customers(HOLDOUT, 10) + customers(TREATMENT, 10)):
        plain = check(proposal(who, f"e{i}", **customer), NOW, None)
        held = check(proposal(who, f"e{i}", **customer), NOW, None, holdout=HALF)
        assert plain.allowed or not held.allowed
        assert plain.allowed or held.blocked_by == plain.blocked_by
        outcomes.add(plain.allowed)
    assert outcomes == ({True} if not customer else {False})


def test_no_action_is_never_held_back(log):
    (held,) = customers(HOLDOUT, 1)
    nothing = proposal(held).model_copy(update={"action": ActionType.NO_ACTION})
    assert HOLDOUT_RULE not in {b.rule_id for b in check(nothing, NOW, None,
                                                         holdout=HALF).blocked_by}


def test_an_unknown_fact_answers_cannot_check_before_the_holdout():
    (held,) = customers(HOLDOUT, 1)
    result = check(proposal(held), NOW, None, unchecked=("contact.require_consent",),
                   holdout=HALF)
    assert HOLDOUT_RULE not in {b.rule_id for b in result.blocked_by}


def test_a_salt_version_may_not_carry_the_salt():
    with pytest.raises(ValueError, match="must not contain"):
        AssignmentSalt.of("s3cret-value", "v-s3cret-value")


# -- the API ----------------------------------------------------------------------------

def test_the_api_holds_out_when_configured(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("RECURA_HOLDOUT_FRACTION", "0.5")
    monkeypatch.setenv("RECURA_ASSIGNMENT_SALT", SALT.value)
    (held,) = customers(HOLDOUT, 1)
    client.post("/records/consent", headers=AUTH, json={
        "customer_id": held, "channel": "sms", "status": "given",
        "at": (NOW - timedelta(days=1)).isoformat()})
    answer = client.post("/policy/check", headers=AUTH,
                         json=json.loads(proposal(held).model_dump_json())).json()
    assert answer["blocked_by"][0]["rule_id"] == HOLDOUT_RULE


def test_a_holdout_without_a_record_stops_the_server(monkeypatch):
    from src.api import gate

    monkeypatch.delenv("RECURA_SHADOW_DB", raising=False)
    monkeypatch.setenv("RECURA_HOLDOUT_FRACTION", "0.5")
    monkeypatch.setenv("RECURA_ASSIGNMENT_SALT", SALT.value)
    with pytest.raises(ValueError, match="needs RECURA_SHADOW_DB"):
        gate.configured_holdout()
    monkeypatch.setenv("RECURA_SHADOW_DB", "sqlite://")
    with pytest.raises(ValueError, match="lasting database"):
        gate.configured_holdout()


def test_the_main_app_will_not_start_on_a_record_it_cannot_open(monkeypatch):
    from fastapi.testclient import TestClient

    import src.api.main as api

    monkeypatch.setenv("RECURA_SHADOW_DB", "not-a-database-url")
    monkeypatch.setenv("RECURA_HOLDOUT_FRACTION", "0.5")
    monkeypatch.setenv("RECURA_ASSIGNMENT_SALT", SALT.value)
    api._check_log_for.cache_clear()
    with pytest.raises(Exception), TestClient(api.app):
        pass
    api._check_log_for.cache_clear()


# -- recura lift ------------------------------------------------------------------------

LATER = NOW + timedelta(days=30)          # every episode below has run its course


def run_test(log, treated_paid: int, held_paid: int, n: int = 40,
             at=NOW, holdout=HALF, start: int = 0) -> tuple[list, list]:
    treated = customers(TREATMENT, n, start)
    held = customers(HOLDOUT, n, start)
    for who in treated + held:
        consented(log, who)
        check(proposal(who, f"pay_{who}"), at, log, holdout=holdout)
    for who in treated[:treated_paid] + held[:held_paid]:
        pay(log, who, at + timedelta(hours=1))
    return treated, held


def pay(log, who, at):
    log.records.episode_event(EpisodeEventRecord(
        customer_id=who, event_id=f"pay_{who}", kind="paid", at=at), at)


def test_lift_compares_paid_rates_by_arm(log):
    run_test(log, treated_paid=30, held_paid=10)
    lift = measure(log.engine, LATER)
    arms = {a.arm: a for a in lift.arms}
    assert (arms[TREATMENT].paid, arms[TREATMENT].customers) == (30, 40)
    assert (arms[HOLDOUT].paid, arms[HOLDOUT].customers) == (10, 40)
    assert lift.difference_pp == 50.0
    assert lift.ci_low_pp > 0 and lift.contaminated == 0
    assert measure(log.engine, LATER) == lift                 # seeded: same every time
    assert "Difference +50.00 percentage points" in render(lift)


def test_an_episode_paid_before_enrolment_is_left_out(log):
    (who,) = customers(TREATMENT, 1)
    consented(log, who)
    pay(log, who, NOW - timedelta(hours=1))
    check(proposal(who, f"pay_{who}"), NOW, log, holdout=HALF)
    lift = measure(log.engine, LATER)
    assert lift.already_paid == 1 and all(a.customers == 0 for a in lift.arms)


def test_an_episode_still_running_is_left_out(log):
    run_test(log, treated_paid=1, held_paid=1, n=2)
    lift = measure(log.engine, NOW + timedelta(days=3))
    assert lift.still_running == 4 and all(a.customers == 0 for a in lift.arms)


def test_only_a_customers_first_episode_counts(log):
    (who,) = customers(TREATMENT, 1)
    consented(log, who)
    check(proposal(who, "first"), NOW, log, holdout=HALF)
    check(proposal(who, "second"), NOW + timedelta(days=2), log, holdout=HALF)
    assert {a.arm: a.customers for a in measure(log.engine, LATER).arms}[TREATMENT] == 1


def test_lift_needs_enough_customers(log):
    run_test(log, treated_paid=3, held_paid=1, n=5)
    lift = measure(log.engine, LATER)
    assert lift.difference_pp is None
    assert "fewer than 30" in render(lift)


def test_a_confirmed_contact_contaminates_a_held_out_customer(log):
    _, held = run_test(log, treated_paid=1, held_paid=1, n=3)
    log.confirm(ConfirmedContact(
        customer_id=held[0], event_id=f"pay_{held[0]}", channel="sms",
        contacted_at=NOW + timedelta(minutes=5)), NOW + timedelta(minutes=10))
    assert measure(log.engine, LATER).contaminated == 1


def test_a_changed_split_stops_the_pooled_difference(log):
    run_test(log, treated_paid=0, held_paid=0, n=40)
    other = Holdout(fraction=0.1, salt=AssignmentSalt.of("another-salt"))
    late = NOW + timedelta(days=40)
    for i in range(400):
        who = f"new_{i}"
        consented(log, who)
        check(proposal(who, f"pay_{who}"), late, log, holdout=other)
        pay(log, who, late + timedelta(hours=1))
    lift = measure(log.engine, late + timedelta(days=30))
    assert lift.difference_pp is None and "split changed" in lift.not_reported_because
    alone = measure(log.engine, late + timedelta(days=30), since=late)
    assert alone.fractions == (0.1,) and alone.not_reported_because is None


def test_since_keeps_each_customers_first_arm(log):
    (held,) = customers(HOLDOUT, 1)
    consented(log, held)
    check(proposal(held, "pay_a"), NOW, log, holdout=HALF)
    other = Holdout(fraction=0.1, salt=AssignmentSalt.of("another-salt"))
    if other.used(held).arm == HOLDOUT:                      # pragma: no cover
        pytest.skip("the second salt also holds this customer out")
    check(proposal(held, "pay_a"), NOW + timedelta(days=2), log, holdout=other)
    whole = measure(log.engine, LATER)
    assert whole.contaminated == 1
    assert {a.arm: a.customers for a in whole.arms}[HOLDOUT] == 1
    later = measure(log.engine, LATER, since=NOW + timedelta(days=1))
    assert all(a.customers == 0 for a in later.arms)         # enrolled before --since


def test_checks_without_a_holdout_are_not_counted(log):
    (who,) = customers(TREATMENT, 1)
    consented(log, who)
    check(proposal(who), NOW, log)
    assert all(a.customers == 0 for a in measure(log.engine, LATER).arms)


def test_ties_in_time_do_not_depend_on_row_order(tmp_path):
    from sqlalchemy import event

    url = f"sqlite:///{tmp_path / 'r.db'}"
    run_test(PolicyCheckLog(create_engine(url, future=True)), 25, 10, n=35)
    reversed_order = create_engine(url, future=True)
    event.listen(reversed_order, "connect", lambda c, _: c.execute(
        "PRAGMA reverse_unordered_selects = ON"))
    assert measure(reversed_order, LATER) == measure(create_engine(url, future=True), LATER)


def test_lift_reads_without_creating_anything(tmp_path):
    from src.lift import NoRecord

    with pytest.raises(NoRecord):
        measure(create_engine(f"sqlite:///{tmp_path / 'empty.db'}", future=True), LATER)


def test_the_cli_prints_the_lift(tmp_path, capsys):
    url = f"sqlite:///{tmp_path / 'r.db'}"
    log = PolicyCheckLog(create_engine(url, future=True))
    run_test(log, treated_paid=2, held_paid=1, n=3)
    assert main(["lift", "--db", url, "--at", LATER.isoformat(), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {a["arm"] for a in out["arms"]} == {TREATMENT, HOLDOUT}


@pytest.mark.parametrize("extra", [[], ["--since", "yesterday"]])
def test_the_cli_refuses_a_missing_record_or_a_bad_time(tmp_path, capsys, monkeypatch, extra):
    monkeypatch.delenv("RECURA_SHADOW_DB", raising=False)
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    args = ["lift"] if not extra else ["lift", "--db", url, *extra]
    assert main(args) == 2
    assert main(["lift", "--db", url]) == 2
