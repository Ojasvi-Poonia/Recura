"""Every count a doc quotes matches the files it describes (eval/doc_counts.py)."""

import os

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


def test_no_doc_quotes_the_test_count():
    readme = (doc_counts.ROOT / "README.md").read_text(encoding="utf-8")
    assert "tests** as of" not in readme
