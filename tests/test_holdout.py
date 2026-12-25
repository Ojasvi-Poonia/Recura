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


def test_the_holdout_never_turns_a_refusal_into_an_allowance(log):
    for i, who in enumerate(customers(HOLDOUT, 20) + customers(TREATMENT, 20)):
        if i % 3:
            consented(log, who)
        plain = check(proposal(who, f"e{i}"), NOW, None)
        held = check(proposal(who, f"e{i}"), NOW, None, holdout=HALF)
        assert plain.allowed or not held.allowed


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


# -- recura lift ------------------------------------------------------------------------

def run_test(log, treated_paid: int, held_paid: int, n: int = 40) -> tuple[list, list]:
    treated, held = customers(TREATMENT, n), customers(HOLDOUT, n)
    for who in treated + held:
        consented(log, who)
        check(proposal(who, f"pay_{who}"), NOW, log, holdout=HALF)
    for who in treated[:treated_paid] + held[:held_paid]:
        log.records.episode_event(EpisodeEventRecord(
            customer_id=who, event_id=f"pay_{who}", kind="paid",
            at=NOW + timedelta(hours=1)), NOW + timedelta(hours=2))
    return treated, held


def test_lift_compares_paid_rates_by_arm(log):
    run_test(log, treated_paid=30, held_paid=10)
    lift = measure(log.engine)
    arms = {a.arm: a for a in lift.arms}
    assert (arms[TREATMENT].paid, arms[TREATMENT].episodes) == (30, 40)
    assert (arms[HOLDOUT].paid, arms[HOLDOUT].episodes) == (10, 40)
    assert lift.difference_pp == 50.0
    assert lift.ci_low_pp > 0 and lift.contaminated == 0
    assert measure(log.engine) == lift                       # seeded: same every time
    assert "Lift +50.00 percentage points" in render(lift)


def test_lift_needs_enough_customers(log):
    run_test(log, treated_paid=3, held_paid=1, n=5)
    lift = measure(log.engine)
    assert lift.difference_pp is None
    assert "Too few customers" in render(lift)


def test_a_confirmed_contact_contaminates_a_held_out_customer(log):
    _, held = run_test(log, treated_paid=1, held_paid=1, n=3)
    log.confirm(ConfirmedContact(
        customer_id=held[0], event_id=f"pay_{held[0]}", channel="sms",
        contacted_at=NOW + timedelta(minutes=5)), NOW + timedelta(minutes=10))
    assert measure(log.engine).contaminated == 1


def test_a_changed_split_is_reported_and_contaminates(log):
    (held,) = customers(HOLDOUT, 1)
    consented(log, held)
    check(proposal(held), NOW, log, holdout=HALF)
    other = Holdout(fraction=0.1, salt=AssignmentSalt.of("another-salt"))
    if other.used(held).arm == HOLDOUT:                      # pragma: no cover
        pytest.skip("the second salt also holds this customer out")
    check(proposal(held), NOW + timedelta(days=2), log, holdout=other)
    lift = measure(log.engine)
    assert lift.contaminated == 1 and len(lift.salt_versions) == 2
    assert "The split changed" in render(lift)


def test_checks_without_a_holdout_are_not_counted(log):
    (who,) = customers(TREATMENT, 1)
    consented(log, who)
    check(proposal(who), NOW, log)
    assert all(a.customers == 0 for a in measure(log.engine).arms)


def test_since_drops_earlier_checks(log):
    run_test(log, treated_paid=1, held_paid=1, n=2)
    assert all(a.customers == 0
               for a in measure(log.engine, since=NOW + timedelta(days=1)).arms)


def test_the_cli_prints_the_lift(tmp_path, capsys):
    url = f"sqlite:///{tmp_path / 'r.db'}"
    log = PolicyCheckLog(create_engine(url, future=True))
    run_test(log, treated_paid=2, held_paid=1, n=3)
    assert main(["lift", "--db", url, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {a["arm"] for a in out["arms"]} == {TREATMENT, HOLDOUT}


def test_the_cli_needs_a_database(capsys, monkeypatch):
    monkeypatch.delenv("RECURA_SHADOW_DB", raising=False)
    assert main(["lift"]) == 2
