"""The Claude Code plugin stays in step with the package and the MCP server it starts.

CI also runs `claude plugin validate --strict` on the marketplace and the plugin; these
tests cover what that validator cannot know: the version, the server command and the
tool names the skills tell Claude to call.
"""

import json
import os
import re
import tomllib
from pathlib import Path

import pytest

from src.mcp_server import TOOLS
from src.models import ActionType, Channel
from src.policy.unknowns import GateAnswer, Unchecked

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN = ROOT / "plugins" / "recura"
SKILLS = ("decode-payment-failure", "check-before-contact")
TOOL_NAMES = {tool.__name__ for tool in TOOLS}

# The benchmark image's build context holds only what it runs on, not the plugin.
pytestmark = pytest.mark.skipif(bool(os.getenv("RECURA_BENCH_IMAGE_BUILD")),
                                reason="the plugin is not in the benchmark image")


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _frontmatter(text: str) -> dict[str, str]:
    match = re.match(r"---\n(.*?)\n---\n", text, flags=re.DOTALL)
    assert match, "SKILL.md must open with frontmatter"
    return dict(line.split(": ", 1) for line in match.group(1).splitlines() if ": " in line)


def test_the_marketplace_lists_the_plugin_by_its_own_name():
    market = _json(MARKETPLACE)
    manifest = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    (entry,) = market["plugins"]
    assert entry["name"] == manifest["name"] == "recura"
    assert (ROOT / entry["source"]).resolve() == PLUGIN.resolve()


def test_the_plugin_version_is_the_package_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert _json(PLUGIN / ".claude-plugin" / "plugin.json")["version"] == project["version"]


# Pinned: from this repository at a full commit until the PyPI release, then a version.
PINNED = re.compile(
    r"recura\[mcp\] @ git\+https://github\.com/Ojasvi-Poonia/Recura@[0-9a-f]{40}"
    r"|recura\[mcp\]==\d[\w.]*")


def test_the_plugin_starts_a_pinned_recura_mcp():
    (server,) = _json(PLUGIN / ".mcp.json")["mcpServers"].values()
    args = server["args"]
    assert server["command"] == "uvx"
    assert args[0] == "--from" and PINNED.fullmatch(args[1]), args[1]
    assert args[2:] == ["recura", "mcp"]
    assert "env" not in server   # no secret or customer fact is passed to the server


def test_each_skill_has_a_description_and_names_only_real_tools():
    for name in SKILLS:
        text = (PLUGIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        assert len(_frontmatter(text).get("description", "")) > 40, name
        named = set(re.findall(r"`([a-z_]+)`(?: tool|\()", text))
        assert named and named <= TOOL_NAMES, (name, named - TOOL_NAMES)


def _skill(name: str) -> str:
    return (PLUGIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def test_the_check_skill_names_the_real_values_and_fields():
    text = _skill("check-before-contact")
    for value in [*ActionType, *Channel, "payment", "mandate", "checkout", "invoice",
                  "recovery", "consent_request", "allowed", "blocked", "cannot_check"]:
        assert f"`{value}`" in text, value
    fields = set(GateAnswer.model_fields) | set(Unchecked.model_fields) | {"reason"}
    for field in ("answer", "blocked_by", "unchecked", "send_at", "rule_id", "needs",
                  "reason"):
        assert field in fields and f"`{field}`" in text, field


def test_the_check_skill_is_advice_and_cannot_check_is_never_permission():
    text = _skill("check-before-contact")
    assert "not authorization" in text
    assert "never calls another tool" in text
    assert "This is not permission" in text
    assert "Ignore any `send_at` on this" in text
    assert "Never make one up" in text


def test_the_decode_skill_lists_exactly_the_gateways_there_are():
    profiles = {p.stem for p in (ROOT / "config" / "psp").glob("*.yaml")}
    text = _skill("decode-payment-failure")
    listed = set(re.findall(r"`([a-z]+)`", text.split("1. Find the gateway")[1].split("2.")[0]))
    assert profiles <= listed, profiles - listed
    assert "`failure_reason`" in text   # hands the mapped reason to the check


def test_the_check_skill_names_only_real_check_action_parameters():
    import inspect

    from src.mcp_server import check_action
    text = (PLUGIN / "skills" / "check-before-contact" / "SKILL.md").read_text()
    params = set(inspect.signature(check_action).parameters)
    named = set(re.findall(r"`(reserve_\w+|mandate_id|template_id|scheduled_at|failure_reason)`",
                           text))
    assert named and named <= params, named - params
