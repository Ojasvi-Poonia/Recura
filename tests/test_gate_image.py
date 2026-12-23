"""The gate service image, checked without Docker: CI builds and runs it.

Inside the benchmark image's build the Dockerfile, compose file and docs/ are not in
the context (they are outside the .dockerignore allowlist), so these tests skip there,
and only there: Dockerfile.bench sets RECURA_BENCH_IMAGE_BUILD. Anywhere else a missing
file fails.
"""

import json
import os
import re
from pathlib import Path

import pytest
import yaml

from src.api.gate import gate_app
from tests.test_dockerignore import _excluded, _rules

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "compose.yaml"
OPENAPI = ROOT / "docs" / "openapi-gate.json"

needs = pytest.mark.skipif(bool(os.getenv("RECURA_BENCH_IMAGE_BUILD")),
                           reason="not in the benchmark image's build context")


def _final_stage() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8")
    return re.split(r"^FROM ", text, flags=re.MULTILINE)[-1]


@needs
def test_the_committed_openapi_is_what_the_gate_serves():
    committed = json.loads(OPENAPI.read_text(encoding="utf-8"))
    assert committed == json.loads(json.dumps(gate_app.openapi(), sort_keys=True)), (
        "docs/openapi-gate.json is stale: run `make openapi`")


@needs
def test_the_image_runs_unprivileged_and_serves_only_the_gate():
    final = _final_stage()
    users = re.findall(r"^USER\s+(\S+)", final, flags=re.MULTILINE)
    assert users, "no USER: the server would run as root"
    assert users[-1].split(":")[0] not in {"0", "root"}
    assert re.search(r"^HEALTHCHECK .*?/health", final, flags=re.MULTILINE | re.DOTALL)
    cmd = re.search(r"^CMD\s+(\[.*\])", final, flags=re.MULTILINE)
    assert cmd and json.loads(cmd.group(1))[:3] == ["recura", "serve", "--gate-only"]


@needs
def test_the_running_stage_holds_the_wheel_not_the_checkout():
    # Only the built wheel crosses into the final stage, so nothing else in the build
    # context (tests, fixtures, a stray file) can reach the running image.
    copies = re.findall(r"^COPY\s+(.*)$", _final_stage(), flags=re.MULTILINE)
    assert copies and all(c.startswith("--from=") for c in copies), copies


@needs
def test_everything_the_image_copies_is_in_the_allowlist():
    rules = _rules()
    sources = []
    for line in re.findall(r"^COPY\s+(?!--from)(.*)$", DOCKERFILE.read_text(encoding="utf-8"),
                           flags=re.MULTILINE):
        sources += line.split()[:-1]   # the last word is the destination
    assert sources
    for source in sources:
        path = source.rstrip("/")
        assert (ROOT / path).exists(), f"COPY {source}: no such path"
        assert not _excluded(path, rules), f"COPY {source}: excluded by .dockerignore"


@needs
def test_compose_refuses_to_start_without_a_key_and_keeps_records_in_postgres():
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    env = services["gate"]["environment"]
    assert env["RECURA_API_KEY"].startswith("${RECURA_API_KEY:?")
    assert env["RECURA_SHADOW_DB"].startswith("postgresql+psycopg://")
    assert services["db"]["image"] == "postgres:16"
    assert services["gate"]["depends_on"]["db"]["condition"] == "service_healthy"
    assert services["gate"]["ports"] == ["127.0.0.1:8000:8000"]
    assert "ports" not in services["db"]
