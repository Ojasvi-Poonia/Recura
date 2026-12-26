"""The contribution policy check on outside pull requests (.github/scripts/pr_policy.py).

It runs with pull_request_target, so the tests hold the two things that make that safe:
no code from the pull request is checked out, and the token can only read.
"""

import importlib.util
import os
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
GITHUB = ROOT / ".github"

pytestmark = pytest.mark.skipif(bool(os.getenv("RECURA_BENCH_IMAGE_BUILD")),
                                reason="the bench image carries no .github/")


@pytest.fixture(scope="module")
def policy():
    spec = importlib.util.spec_from_file_location("pr_policy", GITHUB / "scripts/pr_policy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pull(policy, **kw):
    base = {"user": {"login": "someone"}, "created_at": "2027-01-05T10:00:00Z", "commits": 1,
            "head": {"ref": "fix-typo"}, "body": f"Fixes a typo.\r\n\r\n- [x] {policy.STATEMENT}\r\n"}
    return base | kw


def commit(message="fix a typo", name="Asha Rao", email="asha@example.com"):
    person = {"name": name, "email": email}
    return {"sha": "a" * 40, "commit": {"message": message, "author": person, "committer": person}}


def test_a_persons_own_work_passes(policy):
    signed = commit("fix\n\nCo-authored-by: Claude Dupont <claude@example.fr>\n"
                    "Signed-off-by: Asha Rao <asha@example.com>")
    assert policy.problems(pull(policy), [signed]) == []
    assert policy.problems(pull(policy), [commit(name="Devin", email="devin@example.com")]) == []


@pytest.mark.parametrize("message", [
    "fix\n\nCo-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>",
    "fix\n\nCo-authored-by: Copilot <1+Copilot@users.noreply.github.com>",
    "fix\n\nCo-authored-by: Cursor <cursoragent@cursor.com>",
    "fix\n\nGenerated with [Claude Code](https://claude.com/claude-code)",
    "fix\n\nClaude-Session: https://claude.ai/code/session_1",
])
def test_ai_attribution_in_a_commit_fails(policy, message):
    assert any("Commit aaaaaaaaaa" in p for p in policy.problems(pull(policy), [commit(message)]))


def test_an_ai_author_and_an_ai_branch_fail(policy):
    assert policy.problems(pull(policy), [commit(name="Claude", email="noreply@anthropic.com")])
    assert policy.problems(pull(policy, head={"ref": "codex/fix-typo"}), [commit()])


@pytest.mark.parametrize("body", [None, "", "- [ ] {s}", "{s}", "- [x] I wrote it."])
def test_the_statement_must_be_there_and_ticked(policy, body):
    body = body and body.format(s=policy.STATEMENT)
    assert any("ticked statement" in p for p in policy.problems(pull(policy, body=body), []))


def test_who_and_when_the_policy_applies(policy):
    assert policy.applies_to(pull(policy), "Ojasvi-Poonia")
    assert not policy.applies_to(pull(policy, user={"login": "ojasvi-poonia"}), "Ojasvi-Poonia")
    assert not policy.applies_to(pull(policy, user={"login": "dependabot[bot]"}), "Ojasvi-Poonia")
    assert not policy.applies_to(pull(policy, created_at="2026-12-25T22:28:23Z"), "Ojasvi-Poonia")


def test_the_log_never_repeats_what_the_author_wrote(policy):
    hostile = "::set-output name=x::y\n\nCo-authored-by: Claude <x@anthropic.com>"
    found = policy.problems(pull(policy, body=hostile), [commit(hostile)])
    assert found and not any("set-output" in p for p in found)


def test_the_template_carries_the_statement_unticked(policy):
    template = (GITHUB / "pull_request_template.md").read_text(encoding="utf-8")
    assert f"- [ ] {policy.STATEMENT}" in template


def test_the_check_runs_from_main_and_can_only_read():
    text = (GITHUB / "workflows/pr-policy.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    assert set(workflow["permissions"].values()) == {"read"}
    job = workflow["jobs"]["policy"]
    assert "permissions" not in job
    checkouts = [s for s in job["steps"] if "uses" in s]
    assert [c["with"]["ref"] for c in checkouts] == ["${{ github.event.repository.default_branch }}"]
    assert "pull_request.head" not in text and "head_ref" not in text


def test_only_the_policy_check_uses_pull_request_target_and_every_action_is_pinned():
    for path in (GITHUB / "workflows").glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        triggers = yaml.safe_load(text)[True]     # YAML 1.1 reads the key `on` as True
        assert ("pull_request_target" in triggers) == (path.name == "pr-policy.yml")
        uses = re.findall(r"uses:\s*(\S+)", text)
        assert uses and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses), path.name
