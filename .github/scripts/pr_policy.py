"""Check that outside pull requests use the pull request template.

Run by .github/workflows/pr-policy.yml, which takes this script from main and not from the
pull request. It reads the pull request's description as data and checks one thing: that
the author ticked the template's statement that they have read CONTRIBUTING.md.

Nothing the author wrote is printed, so a crafted description can't reach the runner as a
workflow command.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# Pull requests opened before the policy existed are not held to it.
POLICY_SINCE = "2026-12-27T00:00:00Z"
STATEMENT = "I have read CONTRIBUTING.md and can explain the changes in this pull request."
EXEMPT_BOTS = {"dependabot[bot]"}


def applies_to(pull: dict, owner: str) -> bool:
    author = pull["user"]["login"]
    return (author.lower() != owner.lower() and author not in EXEMPT_BOTS
            and pull["created_at"] >= POLICY_SINCE)


def _has_statement(body: str) -> bool:
    ticked = rf"^\s*[-*] \[[xX]\] {re.escape(STATEMENT)}\s*$"
    return re.search(ticked, body, re.MULTILINE) is not None


def problems(pull: dict) -> list[str]:
    """What the pull request has to put right. Never quotes the author's text."""
    if _has_statement(pull.get("body") or ""):
        return []
    return ["The description doesn't have the ticked statement from the pull request template."]


def main() -> int:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pull, repo = event["pull_request"], event["repository"]
    if not applies_to(pull, repo["owner"]["login"]):
        print("The contribution policy doesn't apply to this pull request.")
        return 0
    found = problems(pull)
    for problem in found:
        print(f"::error::{problem}")
    if found:
        print("See 'Opening a pull request' in CONTRIBUTING.md.")
        return 1
    print("The statement is ticked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
