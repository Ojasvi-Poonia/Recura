"""The Claude Code plugin stays in step with the package and the MCP server it starts.

CI also runs `claude plugin validate --strict` on the marketplace and the plugin; these
tests cover what that validator cannot know: the version, the server command and the
tool names the skills tell Claude to call.
"""

import json
import re
import tomllib
from pathlib import Path

from src.mcp_server import TOOLS

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN = ROOT / "plugins" / "recura"
SKILLS = ("decode-payment-failure", "check-before-contact")
TOOL_NAMES = {tool.__name__ for tool in TOOLS}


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


def test_the_plugin_starts_recura_mcp_with_the_mcp_extra():
    (server,) = _json(PLUGIN / ".mcp.json")["mcpServers"].values()
    args = server["args"]
    assert server["command"] == "uvx"
    assert args[0] == "--from" and args[1].startswith("recura[mcp]")
    assert args[2:] == ["recura", "mcp"]
    assert "env" not in server   # no secret or customer fact is passed to the server


def test_each_skill_has_a_description_and_names_only_real_tools():
    for name in SKILLS:
        text = (PLUGIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        assert len(_frontmatter(text).get("description", "")) > 40, name
        named = set(re.findall(r"`([a-z_]+)`(?: tool|\()", text))
        assert named and named <= TOOL_NAMES, (name, named - TOOL_NAMES)


def test_the_check_skill_never_treats_cannot_check_as_permission():
    text = (PLUGIN / "skills" / "check-before-contact" / "SKILL.md").read_text(encoding="utf-8")
    assert "`check_action`" in text
    assert "act only when its answer is `allowed`" in text
    assert "This is not permission" in text
