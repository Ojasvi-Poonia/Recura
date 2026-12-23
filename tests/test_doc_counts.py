"""Every count a doc quotes matches the files it describes (eval/doc_counts.py)."""

import os
import re

import pytest

from eval import doc_counts

# The benchmark image's build context holds only the files it runs on, not the docs.
pytestmark = pytest.mark.skipif(bool(os.getenv("RECURA_BENCH_IMAGE_BUILD")),
                                reason="docs are not in the benchmark image")


def test_every_quoted_count_is_current():
    assert doc_counts.stale_claims() == []


def test_a_wrong_figure_is_reported_with_both_numbers():
    figures = {**doc_counts.counts(), "rules": 999}
    problems = doc_counts.stale_claims(figures)
    assert problems and all("999" in p for p in problems)
    assert any(p.startswith("README.md") for p in problems)


def test_every_occurrence_is_checked_not_only_the_first():
    # README quotes the live rule count in more than one place; each is its own claim.
    figures = {**doc_counts.counts(), "rules": 999}
    readme = [p for p in doc_counts.stale_claims(figures) if p.startswith("README.md")]
    assert len(readme) >= 2


def test_both_ends_of_the_braintree_range_are_checked():
    figures = {**doc_counts.counts(), "braintree_range": "2109\u20139999"}
    assert any("braintree_range" in p for p in doc_counts.stale_claims(figures))


def test_the_fixture_manifest_is_not_counted_as_a_response():
    files = len(list((doc_counts.ROOT / "fixtures").glob("*.json")))
    assert (doc_counts.ROOT / "fixtures" / "MANIFEST.json").exists()
    assert doc_counts.counts()["fixtures"] == files - 1


def test_no_doc_quotes_the_size_of_the_whole_suite():
    # A subset ("71 adversarial tests") is a fact about those tests; the total moves daily.
    readme = (doc_counts.ROOT / "README.md").read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,2},\d{3} tests\b|\b\d{3,} tests\b", readme)
