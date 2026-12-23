"""The counts the docs quote, worked out from the files they describe.

Every number a reader might check (rules in the contract, codes transcribed per gateway,
cached model responses) is computed here, and each place a doc quotes one is listed in
CLAIMS. `make counts` prints the figures and every claim that disagrees;
tests/test_doc_counts.py fails on any. Counts that change with every commit, such as the
number of tests, are not quoted in the docs at all.
"""

from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _rows(relative: str) -> list[dict[str, str]]:
    with (ROOT / relative).open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def counts() -> dict[str, int]:
    from src.models import Recoverability
    from src.policy.engine import load_policy, rule_ids
    from src.taxonomy.mapping import MAPPING

    braintree = _rows("data/psp_codes/braintree_processor_responses.csv")
    return {
        "rules": len(rule_ids()),
        "benchmark_rules": len(rule_ids(load_policy(str(ROOT / "config/benchmark_policy.yaml")))),
        "razorpay_reasons": len(_rows("data/razorpay_error_reasons.csv")),
        "razorpay_merchant": sum(m.recoverability is Recoverability.MERCHANT_CONFIG
                                 for m in MAPPING.values()),
        "stripe_codes": len(_rows("data/stripe_decline_codes.csv")),
        "cashfree_codes": len(_rows("data/psp_codes/cashfree_upi.csv")),
        "phonepe_codes": len({r["error_code"] for r in _rows("data/psp_codes/phonepe.csv")}),
        "phonepe_rows": len(_rows("data/psp_codes/phonepe.csv")),
        "juspay_statuses": len(_rows("data/psp_codes/juspay_failure_statuses.csv")),
        "adyen_reasons": len(_rows("data/psp_codes/adyen_refusal_reasons.csv")),
        # One row is the 2109-2999 range, quoted separately.
        "braintree_codes": sum(r["code"].isdigit() for r in braintree),
        "checkout_codes": len(_rows("data/psp_codes/checkout_response_codes.csv")),
        "fixtures": len(list((ROOT / "fixtures").glob("*.json"))),
    }


# (file, pattern with one number group, count it must equal)
CLAIMS: tuple[tuple[str, str, str], ...] = (
    ("README.md", r"all (\d+) published reasons", "razorpay_reasons"),
    ("README.md", r"all (\d+) card decline codes", "stripe_codes"),
    ("README.md", r"all (\d+) UPI codes", "cashfree_codes"),
    ("README.md", r"(\d+) error codes; v2 order status", "phonepe_codes"),
    ("README.md", r"its (\d+) failure statuses", "juspay_statuses"),
    ("README.md", r"all (\d+) refusal reasons", "adyen_reasons"),
    ("README.md", r"all (\d+) decline codes and the 2109", "braintree_codes"),
    ("README.md", r"all (\d+) soft, hard and risk codes", "checkout_codes"),
    ("README.md", r"(\d+) of \d+ Razorpay error codes are \*merchant\*", "razorpay_merchant"),
    ("README.md", r"\d+ of (\d+) Razorpay error codes are \*merchant\*", "razorpay_reasons"),
    ("README.md", r"(\d+) deterministic rules the model", "rules"),
    ("README.md", r"the benchmark runs the frozen (\d+)", "benchmark_rules"),
    ("README.md", r"policy/ +(\d+) deterministic rules", "rules"),
    ("README.md", r"\*\*(\d+) real Razorpay error codes\*\*", "razorpay_reasons"),
    ("ARCHITECTURE.md", r"holds (\d+) reason codes transcribed", "razorpay_reasons"),
    ("ARCHITECTURE.md", r"`policy.yaml` is (\d+) rules", "rules"),
    ("ARCHITECTURE.md", r"frozen copy with (\d+)", "benchmark_rules"),
    ("RESULTS.md", r"contains (\d+) cached model responses", "fixtures"),
    ("Dockerfile.bench", r"ships (\d+) cached model responses", "fixtures"),
    ("docs/ROADMAP.md", r"Policy contract, (\d+) rules", "rules"),
    ("docs/ROADMAP.md", r"frozen (\d+)-rule copy", "benchmark_rules"),
    ("docs/GATEWAYS.md", r"all (\d+) published reasons", "razorpay_reasons"),
    ("docs/GATEWAYS.md", r"\| (\d+) card decline codes", "stripe_codes"),
    ("docs/GATEWAYS.md", r"\| (\d+) UPI codes", "cashfree_codes"),
    ("docs/GATEWAYS.md", r"\| (\d+) error codes \(\d+ rows\)", "phonepe_codes"),
    ("docs/GATEWAYS.md", r"\| \d+ error codes \((\d+) rows\)", "phonepe_rows"),
    ("docs/GATEWAYS.md", r"\| (\d+) failure statuses", "juspay_statuses"),
    ("docs/GATEWAYS.md", r"\| (\d+) refusal reasons", "adyen_reasons"),
    ("docs/GATEWAYS.md", r"\| (\d+) decline codes \+ the 2109", "braintree_codes"),
    ("docs/GATEWAYS.md", r"\| (\d+) soft, hard and risk codes", "checkout_codes"),
)


def stale_claims(figures: dict[str, int] | None = None) -> list[str]:
    """Every claim that is missing from its file or quotes the wrong number."""
    figures = figures if figures is not None else counts()
    problems = []
    for relative, pattern, key in CLAIMS:
        path = ROOT / relative
        if not path.exists():
            problems.append(f"{relative}: file is missing")
            continue
        match = re.search(pattern, path.read_text(encoding="utf-8"))
        if match is None:
            problems.append(f"{relative}: no text matches {pattern!r}")
        elif int(match.group(1)) != figures[key]:
            problems.append(f"{relative}: says {match.group(1)} for {key}, "
                            f"the files give {figures[key]}")
    return problems


def main() -> int:
    figures = counts()
    for key, value in figures.items():
        print(f"{key:20} {value}")
    problems = stale_claims(figures)
    for problem in problems:
        print(f"STALE  {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
