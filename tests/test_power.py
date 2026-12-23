import math

import pytest

from eval import power


def test_unclustered_two_arm_size_matches_the_textbook_figure():
    # p0=0.10, p1=0.12, equal split, alpha 0.05 two-sided, 80% power: about 3,839 per arm.
    assert power.events_needed(0.10, 0.02, 0.5) == 7677


def test_no_clustering_means_no_inflation():
    assert power.design_effect(7.0, 0.0) == 1.0
    assert power.design_effect(1.0, 0.3) == 1.0
    assert power.design_effect(11.0, 0.1) == pytest.approx(2.0)


def test_smaller_lifts_and_smaller_holdouts_need_more():
    rows = {(r.baseline, r.lift_points, r.holdout): r for r in power.table()}
    for baseline in power.BASELINES:
        for holdout in power.HOLDOUTS:
            sizes = [rows[(baseline, lift, holdout)].customers for lift in power.LIFTS_POINTS]
            assert sizes == sorted(sizes, reverse=True)
        for lift in power.LIFTS_POINTS:
            assert rows[(baseline, lift, 0.10)].events > rows[(baseline, lift, 0.20)].events


def test_customers_cover_the_events_at_the_stated_rate():
    m = power.DEFAULT_EVENTS_PER_CUSTOMER
    for row in power.table():
        assert row.customers == math.ceil(row.events / m)


def test_bad_inputs_are_refused():
    with pytest.raises(ValueError):
        power.events_needed(0.99, 0.05, 0.2)
    with pytest.raises(ValueError):
        power.events_needed(0.10, 0.02, 1.0)
    with pytest.raises(ValueError):
        power.design_effect(0.5, 0.05)


def test_the_committed_page_is_current():
    assert power.OUT.read_text(encoding="utf-8") == power.render()


def test_main_writes_the_given_assumptions(tmp_path):
    out = tmp_path / "power.md"
    assert power.main(["--events-per-customer", "1", "--icc", "0", "--out", str(out)]) == 0
    page = out.read_text(encoding="utf-8")
    assert "design effect 1.00" in page
    assert "synthetic cohort" not in page
    assert "assumed" not in page
