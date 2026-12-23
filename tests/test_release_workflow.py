"""The release workflow must match PyPI's trusted publisher and publish nothing by accident.

PyPI accepts an upload only from the repository, workflow file and environment named
in its publisher for `recura`, and a version can never be uploaded twice. So the names
are pinned here, the workflow runs only on a published release, and only the publish
job can mint the token.
"""

import os
import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"

pytestmark = pytest.mark.skipif(bool(os.environ.get("RECURA_BENCH_IMAGE_BUILD")),
                                reason="the bench image carries no .github/")


def _workflow() -> dict:
    data = yaml.safe_load(WORKFLOW.read_text())
    data["on"] = data.pop(True, data.get("on"))   # YAML 1.1 reads the key `on` as True
    return data


def test_it_runs_only_when_a_full_release_from_main_is_published():
    wf = _workflow()
    assert wf["on"] == {"release": {"types": ["published"]}}
    build = wf["jobs"]["build"]
    assert build["if"] == "${{ !github.event.release.prerelease }}"
    runs = [step.get("run", "") for step in build["steps"]]
    assert any("merge-base --is-ancestor" in r and "origin/main" in r for r in runs)


def test_only_the_publish_job_in_the_pypi_environment_can_mint_a_token():
    wf = _workflow()
    assert wf["permissions"] == {"contents": "read"}
    jobs = wf["jobs"]
    assert jobs["publish"]["environment"]["name"] == "pypi"
    assert jobs["publish"]["permissions"] == {"id-token": "write"}
    assert jobs["publish"]["needs"] == "build"
    assert all("permissions" not in job for name, job in jobs.items() if name != "publish")
    assert "id-token" not in WORKFLOW.read_text().replace("id-token: write   #", "", 1)


def test_every_action_is_pinned_to_a_full_commit():
    uses = re.findall(r"uses:\s*(\S+)", WORKFLOW.read_text())
    assert uses and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u) for u in uses), uses
    assert any(u.startswith("pypa/gh-action-pypi-publish@") for u in uses)


def test_the_package_version_agrees_everywhere():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    init = (ROOT / "src" / "__init__.py").read_text()
    assert f'__version__ = "{version}"' in init
    assert f"## {version}" in (ROOT / "CHANGELOG.md").read_text()
