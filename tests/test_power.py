import collections
import json
import math
import statistics
from pathlib import Path

import pytest

from eval import power

COHORT = Path(__file__).resolve().parents[1] / "data" / "cohort.json"


def test_unclustered_two_arm_size_matches_the_textbook_figure():
    # p0=0.10, p1=0.12, equal split, alpha 0.05 two-sided, 80% power: about 3,839 per arm.
    assert power.failures_needed(0.10, 0.02, 0.5) == 7677


def test_unequal_allocation_puts_the_variance_on_the_right_arm():
    # Computed independently of this module. Swapping the arms' denominators changes both.
    assert power.failures_needed(0.10, 0.02, 0.10) == 19963
    assert power.failures_needed(0.10, 0.02, 0.90) == 22684


def test_design_effect_for_equal_and_unequal_clusters():
    assert power.design_effect(7.0, 0.0, 0.5) == 1.0
    assert power.design_effect(1.0, 0.3) == 1.0
    assert power.design_effect(11.0, 0.1) == pytest.approx(2.0)
    assert power.design_effect(4.0, 0.1, 0.5) == pytest.approx(1 + 0.1 * (4 * 1.25 - 1))


def test_a_clustered_row_end_to_end():
    row = power.table(4.0, 0.10, 0.0)[0]
    assert (row.baseline, row.lift_points, row.holdout) == (0.10, 2, 0.10)
    assert row.failures == 25952
    assert (row.holdout_customers, row.treated_customers) == (649, 5840)


def test_the_defaults_are_the_frozen_cohorts_payment_failures():
    if not COHORT.exists():
        pytest.skip("run `make seed` first")
    events = json.loads(COHORT.read_text(encoding="utf-8"))
    counts = collections.Counter(e["customer_id"] for e in events if e["source_type"] == "payment")
    sizes = list(counts.values())
    mean = statistics.fmean(sizes)
    assert mean == pytest.approx(power.DEFAULT_FAILURES_PER_CUSTOMER)
    assert statistics.pstdev(sizes) / mean == pytest.approx(power.DEFAULT_CV, abs=0.005)


def test_smaller_lifts_and_smaller_holdouts_need_more():
    rows = {(r.baseline, r.lift_points, r.holdout): r for r in power.table()}
    for baseline in power.BASELINES:
        for holdout in power.HOLDOUTS:
            sizes = [rows[(baseline, lift, holdout)].failures for lift in power.LIFTS_POINTS]
            assert sizes == sorted(sizes, reverse=True)
        for lift in power.LIFTS_POINTS:
            assert rows[(baseline, lift, 0.10)].failures > rows[(baseline, lift, 0.20)].failures


def test_each_arm_has_its_share_of_the_failures():
    m = power.DEFAULT_FAILURES_PER_CUSTOMER
    for row in power.table():
        assert row.holdout_customers == math.ceil(row.failures * row.holdout / m)
        assert row.treated_customers == math.ceil(row.failures * (1 - row.holdout) / m)


@pytest.mark.parametrize(
    "call",
    [
        lambda: power.failures_needed(0.99, 0.05, 0.2),
        lambda: power.failures_needed(0.10, 0.02, 1.0),
        lambda: power.failures_needed(0.10, 0.02, 0.2, alpha=1.5),
        lambda: power.failures_needed(0.10, 0.02, 0.2, power=1.0),
        lambda: power.failures_needed(0.10, 0.02, 0.2, deff=0.0),
        lambda: power.failures_needed(0.10, 0.02, 0.2, deff=math.inf),
        lambda: power.design_effect(0.5, 0.05),
        lambda: power.design_effect(math.nan, 0.05),
        lambda: power.design_effect(4.0, 1.5),
        lambda: power.design_effect(4.0, 0.05, -0.1),
    ],
)
def test_bad_inputs_are_refused(call):
    with pytest.raises(ValueError):
        call()


def test_the_committed_page_is_current():
    assert power.OUT.read_text(encoding="utf-8") == power.render()


def test_supplied_figures_are_labelled_as_supplied(tmp_path):
    out = tmp_path / "pilot.md"
    argv = ["--failures-per-customer", "1", "--cv", "0", "--icc", "0.05", "--out", str(out)]
    assert power.main(argv) == 0
    page = out.read_text(encoding="utf-8")
    assert "design effect 1.00" in page
    assert "synthetic cohort" not in page
    assert "assumed" not in page
    assert power.OUT.read_text(encoding="utf-8") == power.render()


def test_a_bad_figure_exits_with_a_message(tmp_path, capsys):
    with pytest.raises(SystemExit):
        power.main(["--icc", "2", "--out", str(tmp_path / "x.md")])
    assert "ICC" in capsys.readouterr().err
