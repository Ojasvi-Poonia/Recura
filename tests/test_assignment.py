"""Arm assignment tests.

The split is what every later lift claim rests on. It has to be stable, recomputable by
an outsider, and blind to everything except the customer id.
"""

from itertools import pairwise

import pytest

from src.assignment import (
    DEFAULT_SALT,
    DEFAULT_SALT_VERSION,
    HOLDOUT,
    HOLDOUT_FRACTION,
    PUBLIC_DEFAULT,
    SALT_ENV,
    SALT_VERSION_ENV,
    TREATMENT,
    AssignmentSalt,
    assign_arm,
    fingerprint,
    salt_from_env,
)

CUSTOMERS = [f"cust_{i}" for i in range(20_000)]


def test_a_customer_always_lands_in_the_same_arm():
    assert [assign_arm(c) for c in CUSTOMERS[:500]] == [assign_arm(c) for c in CUSTOMERS[:500]]


def test_the_holdout_share_is_the_fraction_asked_for():
    held = sum(assign_arm(c) == HOLDOUT for c in CUSTOMERS) / len(CUSTOMERS)

    assert held == pytest.approx(HOLDOUT_FRACTION, abs=0.01)


@pytest.mark.parametrize("fraction, only", [(0.0, TREATMENT), (1.0, HOLDOUT)])
def test_the_extremes_put_everyone_in_one_arm(fraction, only):
    assert {assign_arm(c, fraction) for c in CUSTOMERS[:500]} == {only}


def test_shrinking_the_holdout_never_moves_a_treated_customer_into_it():
    """A pilot shrinks its holdout once the effect is shown. Customers already being
    treated must stay treated, or the comparison restarts from nothing."""
    treated_at_20 = {c for c in CUSTOMERS if assign_arm(c, 0.20) == TREATMENT}
    treated_at_05 = {c for c in CUSTOMERS if assign_arm(c, 0.05) == TREATMENT}

    assert treated_at_20 <= treated_at_05


def test_a_new_salt_is_a_new_randomisation():
    moved = sum(assign_arm(c, salt="a") != assign_arm(c, salt="b") for c in CUSTOMERS[:2000])

    assert moved > 400        # 2 x 0.2 x 0.8 of 2,000 would move by chance


@pytest.mark.parametrize("fraction", [-0.1, 1.5])
def test_an_impossible_fraction_is_refused(fraction):
    with pytest.raises(ValueError):
        assign_arm("cust_1", fraction)


def test_similar_ids_are_not_assigned_together():
    """Sequential ids must not form runs; a hash, not a modulus."""
    arms = [assign_arm(f"cust_{i}") for i in range(200)]
    switches = sum(a != b for a, b in pairwise(arms))

    assert switches > 30


# -- the salt as configuration ------------------------------------------------------


@pytest.mark.parametrize("env", [{}, {SALT_ENV: ""}, {SALT_ENV: "   "}])
def test_no_configured_salt_means_the_public_default(env):
    salt = salt_from_env(env)
    assert salt == PUBLIC_DEFAULT
    assert salt.is_public_default
    assert (salt.value, salt.version) == (DEFAULT_SALT, DEFAULT_SALT_VERSION)


def test_a_configured_salt_is_used_and_versioned_by_fingerprint():
    salt = salt_from_env({SALT_ENV: "a-private-salt"})
    assert salt.value == "a-private-salt"
    assert not salt.is_public_default
    assert salt.version == fingerprint("a-private-salt")
    assert "a-private-salt" not in salt.version


def test_an_operator_version_label_wins_over_the_fingerprint():
    salt = salt_from_env({SALT_ENV: "a-private-salt", SALT_VERSION_ENV: "2026-12"})
    assert salt.version == "2026-12"


def test_different_salts_get_different_versions():
    assert fingerprint("a") != fingerprint("b")
    assert fingerprint("a") == fingerprint("a")


@pytest.mark.parametrize("env", [
    {SALT_VERSION_ENV: "2026-12"},                                  # version, no salt
    {SALT_ENV: "a-private-salt", SALT_VERSION_ENV: DEFAULT_SALT_VERSION},  # borrowed name
    {SALT_ENV: DEFAULT_SALT, SALT_VERSION_ENV: "private-v2"},       # public, relabelled
])
def test_a_version_that_would_misdescribe_the_salt_is_refused(env):
    with pytest.raises(ValueError):
        salt_from_env(env)


def test_the_salt_value_never_appears_in_its_repr():
    salt = AssignmentSalt.of("do-not-log-me", "v9")
    assert "do-not-log-me" not in repr(salt)
    assert "do-not-log-me" not in str(salt)
    assert "v9" in repr(salt)
