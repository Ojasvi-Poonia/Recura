import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_registry_metadata_matches_package_and_readme():
    server = json.loads((ROOT / "server.json").read_text())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    readme = (ROOT / "README.md").read_text()

    marker = re.search(r"<!--\s*mcp-name:\s*([^\s]+)\s*-->", readme)
    assert marker, "README must include its MCP ownership marker"
    assert server["name"] == marker.group(1)
    assert server["version"] == project["version"]
    assert len(server["description"]) <= 100

    pypi_packages = [package for package in server["packages"]
                     if package["registryType"] == "pypi"]
    assert len(pypi_packages) == 1
    assert pypi_packages[0]["identifier"] == project["name"]
    assert pypi_packages[0]["version"] == project["version"]

    # `recura mcp` needs the mcp extra, so uvx must install recura[mcp].
    runtime = {a.get("name"): a.get("value") for a in pypi_packages[0]["runtimeArguments"]}
    assert runtime.get("--from") == f"{project['name']}[mcp]"
    assert [a["value"] for a in pypi_packages[0]["packageArguments"]] == ["mcp"]
