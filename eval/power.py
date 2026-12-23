"""How many customers a real holdout needs: the power table behind docs/POWER.md.

A pilot assigns customers, not failed payments, to the holdout (src/assignment.py), and
recovery is measured per failed payment. Failures from one customer are correlated, so
the count a two-proportion test asks for is inflated by the design effect for clusters
of unequal size

    DEFF = 1 + ICC * (m * (1 + CV^2) - 1)

where m is the mean number of failed payments per customer over the pilot window, CV the
coefficient of variation of that count across customers, and ICC the intra-customer
correlation of recovery. With CV = 0 it is the familiar 1 + (m - 1) * ICC. The count
itself is the normal-approximation sample size for two proportions with unequal
allocation (unpooled variance):

    failures = (z_{1-alpha/2} + z_{1-beta})^2 * (p0(1-p0)/h + p1(1-p1)/(1-h)) / d^2 * DEFF

with p0 the holdout's recovery rate, p1 = p0 + d, d the lift in absolute points and h
the share of customers held out. Each arm's customers are its failures divided by m,
rounded up, which assumes the two arms fail at the same rate.

Regenerate docs/POWER.md with `make power-table`. Size your own pilot without touching
the committed page: `make power-table M=… CV=… ICC=… OUT=pilot.md`.
"""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass
from pathlib import Path
from statistics import NormalDist

ALPHA = 0.05  # two-sided
POWER = 0.80
BASELINES = (0.10, 0.20, 0.30)
LIFTS_POINTS = (2, 3, 5)
HOLDOUTS = (0.10, 0.20)
# Failed payments per customer in the frozen synthetic cohort (`make seed`): 5,492
# payment failures from 1,373 customers, 1 to 12 each. Synthetic, so a pilot should
# replace both figures with its own. tests/test_power.py recomputes them from the cohort.
DEFAULT_FAILURES_PER_CUSTOMER = 5_492 / 1_373
DEFAULT_CV = 0.49
# An assumption, not a measurement: no real recovery data is in this repository.
DEFAULT_ICC = 0.05
OUT = Path(__file__).resolve().parents[1] / "docs" / "POWER.md"


@dataclass(frozen=True)
class Requirement:
    baseline: float
    lift_points: int
    holdout: float
    failures: int
    holdout_customers: int
    treated_customers: int


def design_effect(failures_per_customer: float, icc: float, cv: float = 0.0) -> float:
    if not (math.isfinite(failures_per_customer) and failures_per_customer >= 1):
        raise ValueError("need a finite mean of at least one failure per customer")
    if not (0 <= icc <= 1 and math.isfinite(cv) and cv >= 0):
        raise ValueError("need 0 <= ICC <= 1 and a finite CV >= 0")
    return 1 + icc * (failures_per_customer * (1 + cv * cv) - 1)


def failures_needed(
    baseline: float,
    lift: float,
    holdout: float,
    *,
    alpha: float = ALPHA,
    power: float = POWER,
    deff: float = 1.0,
) -> int:
    """Failed payments, both arms together, to detect an absolute `lift` over `baseline`."""
    treated = baseline + lift
    if not (0 < baseline < 1 and 0 < treated < 1 and lift > 0 and 0 < holdout < 1):
        raise ValueError("rates must lie in (0, 1), the lift must be positive")
    if not (0 < alpha < 1 and 0 < power < 1 and math.isfinite(deff) and deff >= 1):
        raise ValueError("need 0 < alpha < 1, 0 < power < 1 and a design effect >= 1")
    z = NormalDist().inv_cdf(1 - alpha / 2) + NormalDist().inv_cdf(power)
    variance = baseline * (1 - baseline) / holdout + treated * (1 - treated) / (1 - holdout)
    return math.ceil(z * z * variance / (lift * lift) * deff)


def table(
    failures_per_customer: float = DEFAULT_FAILURES_PER_CUSTOMER,
    icc: float = DEFAULT_ICC,
    cv: float = DEFAULT_CV,
) -> list[Requirement]:
    deff = design_effect(failures_per_customer, icc, cv)
    rows = []
    for baseline in BASELINES:
        for lift in LIFTS_POINTS:
            for holdout in HOLDOUTS:
                n = failures_needed(baseline, lift / 100, holdout, deff=deff)
                rows.append(
                    Requirement(
                        baseline,
                        lift,
                        holdout,
                        n,
                        math.ceil(n * holdout / failures_per_customer),
                        math.ceil(n * (1 - holdout) / failures_per_customer),
                    )
                )
    return rows


def render(
    failures_per_customer: float | None = None,
    icc: float | None = None,
    cv: float | None = None,
) -> str:
    """The page. An argument left as None takes its default and is labelled as such."""
    m = DEFAULT_FAILURES_PER_CUSTOMER if failures_per_customer is None else failures_per_customer
    rho = DEFAULT_ICC if icc is None else icc
    spread = DEFAULT_CV if cv is None else cv
    deff = design_effect(m, rho, spread)
    m_source = "the synthetic cohort" if failures_per_customer is None else "supplied"
    cv_source = "the synthetic cohort" if cv is None else "supplied"
    icc_source = "assumed" if icc is None else "supplied"
    lines = [
        "# Power table for a real holdout",
        "",
        "<!-- Generated by `make power-table` (eval/power.py). Do not edit by hand. -->",
        "",
        "How many customers, and how many failed payments, a pilot needs before a lift in",
        "recovery can be told apart from chance. Customers are the unit of assignment;",
        "recovery is measured per failed payment.",
        "",
        f"- Two-sided alpha {ALPHA}, power {POWER:.0%}, normal approximation, unpooled variance.",
        (
            f"- Clustering: {m:.2f} failed payments per customer ({m_source}), CV {spread:.2f} "
            f"({cv_source}), ICC {rho} ({icc_source}), so design effect {deff:.2f}."
        ),
        "- Customers per arm assume both arms fail at the same rate over the pilot window.",
        "- Lift is in absolute percentage points over the holdout's recovery rate.",
        "",
        "Size your own pilot with `make power-table M=… CV=… ICC=… OUT=pilot.md`.",
        "",
    ]
    rows = table(m, rho, spread)
    for baseline in BASELINES:
        lines += [
            f"## Holdout recovers {baseline:.0%}",
            "",
            "| Lift | Holdout share | Holdout customers | Treated customers | Failed payments |",
            "|---|---|---:|---:|---:|",
        ]
        lines += [
            f"| +{r.lift_points} pts | {r.holdout:.0%} | {r.holdout_customers:,} "
            f"| {r.treated_customers:,} | {r.failures:,} |"
            for r in rows
            if r.baseline == baseline
        ]
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write the holdout power table.")
    ap.add_argument("--failures-per-customer", type=float, default=None)
    ap.add_argument("--cv", type=float, default=None)
    ap.add_argument("--icc", type=float, default=None)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    try:
        page = render(args.failures_per_customer, args.icc, args.cv)
    except ValueError as exc:
        ap.error(str(exc))
    args.out.write_text(page, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
