"""Hold outside pull requests to the contribution policy in CONTRIBUTING.md.

Run by .github/workflows/pr-policy.yml, which takes this script from main and not from the
pull request. It reads the pull request's description, branch name and commit messages as data, and
checks two things a script can check:

  - the author ticked the statement that the work and its description are their own;
  - nothing in it carries an AI tool's own attribution.

It can't tell who wrote a change, and doesn't claim to. The maintainer judges that in
review. Nothing the author wrote is printed: the log names the commit and the marker, so
a crafted message can't reach the runner as a workflow command.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

# Pull requests opened before the policy existed are not held to it.
POLICY_SINCE = "2026-12-27T00:00:00Z"
STATEMENT = "I wrote this change and this description myself, without AI tools."
EXEMPT_BOTS = {"dependabot[bot]"}

# Tools are told apart by address, not by name: people are called Claude and Devin too.
_AI_EMAIL = (r"[^<>\s]*(?:@anthropic\.com|@openai\.com|@cursor\.com|@aider\.chat"
             r"|\bcopilot@users\.noreply\.github\.com"
             r"|(?:copilot|claude|codex|devin|gemini|jules)[\w-]*\[bot\]@[^<>\s]*)")
_TOOLS = (r"claude code|claude|(?:github )?copilot|chatgpt|openai codex|codex|cursor|"
          r"gemini|devin|aider|windsurf")
MARKERS = (
    ("an AI tool as co-author",
     re.compile(rf"^co-authored-by:[^<\n]*<{_AI_EMAIL}>", re.IGNORECASE | re.MULTILINE)),
    ("a \"generated with\" line from an AI tool",
     re.compile(rf"\bgenerated (?:with|by) \[?(?:{_TOOLS})\b", re.IGNORECASE)),
    ("an AI session link",
     re.compile(r"^claude-session:|https://(?:claude\.ai/code|chatgpt\.com/codex|"
                r"app\.devin\.ai|cursor\.com/agents)\b", re.IGNORECASE | re.MULTILINE)),
)
AI_EMAIL = re.compile(_AI_EMAIL, re.IGNORECASE)
AI_BRANCH = re.compile(r"(?:claude|codex|copilot|cursor|devin)/", re.IGNORECASE)


def applies_to(pull: dict, owner: str) -> bool:
    author = pull["user"]["login"]
    return (author.lower() != owner.lower() and author not in EXEMPT_BOTS
            and pull["created_at"] >= POLICY_SINCE)


def _has_statement(body: str) -> bool:
    ticked = rf"^\s*[-*] \[[xX]\] {re.escape(STATEMENT)}\s*$"
    return re.search(ticked, body, re.MULTILINE) is not None


def problems(pull: dict, commits: list[dict]) -> list[str]:
    """What the pull request has to put right. Never quotes the author's text."""
    body = pull.get("body") or ""
    found = []
    if not _has_statement(body):
        found.append("The description doesn't have the ticked statement from the pull "
                     "request template.")
    found += [f"The description has {name}." for name, marker in MARKERS if marker.search(body)]
    if AI_BRANCH.match(pull["head"]["ref"]):
        found.append("The branch is named the way an AI tool names its branches.")
    for commit in commits:
        sha, data = commit["sha"][:10], commit["commit"]
        found += [f"Commit {sha} has {name}." for name, marker in MARKERS
                  if marker.search(data["message"])]
        people = [data.get("author") or {}, data.get("committer") or {}]
        if any(AI_EMAIL.fullmatch(p.get("email") or "") for p in people):
            found.append(f"Commit {sha} is authored or committed by an AI tool.")
    return found


def fetch_commits(repo: str, number: int, token: str) -> list[dict]:
    commits: list[dict] = []
    for page in range(1, 4):                      # GitHub lists at most 250 commits
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/pulls/{int(number)}/commits"
            f"?per_page=100&page={page}",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            batch = json.load(response)
        commits += batch
        if len(batch) < 100:
            break
    return commits


def main() -> int:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pull, repo = event["pull_request"], event["repository"]
    if not applies_to(pull, repo["owner"]["login"]):
        print("The contribution policy doesn't apply to this pull request.")
        return 0
    commits = fetch_commits(repo["full_name"], pull["number"], os.environ["GITHUB_TOKEN"])
    found = problems(pull, commits)
    if len(commits) < pull["commits"]:
        found.append("There are too many commits to check. Please split the pull request.")
    for problem in found:
        print(f"::error::{problem}")
    if found:
        print("See 'Your own work' in CONTRIBUTING.md.")
        return 1
    print("The statement is ticked and no AI attribution was found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
