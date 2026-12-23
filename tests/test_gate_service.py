"""The contract check served on its own: same answers, none of the decision stack loaded."""
import json
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

import src.api.main as api
from src.api import gate
from src.clock import VirtualClock
from tests.test_contact_holds import NOW, proposal

API_KEY = "key_gate_only"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(gate.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'gate.db'}")
    monkeypatch.setenv(gate.API_KEY_ENV, API_KEY)
    monkeypatch.setattr(gate, "_clock", VirtualClock(NOW))
    gate._check_log_for.cache_clear()
    yield TestClient(gate.gate_app)
    gate._check_log_for.cache_clear()


def auth(key=API_KEY):
    return {"Authorization": f"Bearer {key}"}


def test_importing_the_gate_loads_no_model_or_agent_module():
    code = ("import sys, json, src.api.gate\n"
            "print(json.dumps(sorted(m for m in sys.modules if m.startswith(("
            "'src.agent', 'src.decide', 'src.shadow', 'recura.agent', 'recura.decide', "
            "'recura.shadow', 'anthropic', 'google.genai')))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert json.loads(out) == []


def test_the_gate_app_answers_a_check_and_records_a_consent(client):
    body = proposal().model_dump(mode="json")
    assert client.post("/policy/check", json=body).status_code == 401
    first = client.post("/policy/check", json=body, headers=auth())
    assert first.status_code == 200
    assert first.json()["allowed"] is False      # no consent on record yet
    stored = client.post("/records/consent", headers=auth(), json={
        "customer_id": "cust_1", "channel": "sms", "status": "given",
        "at": "2026-01-01T00:00:00+05:30"})
    assert stored.status_code == 200, stored.text
    assert client.post("/policy/check", json=body, headers=auth()).json()["allowed"] is True


def test_the_gate_health_says_what_is_configured(client):
    assert client.get("/health").json() == {
        "status": "ok", "service": "recura-gate", "records_kept": True,
        "api_key_configured": True}


def test_the_gate_fails_closed_without_an_api_key(client, monkeypatch):
    monkeypatch.delenv(gate.API_KEY_ENV)
    assert client.post("/policy/check", json=proposal().model_dump(mode="json"),
                       headers=auth()).status_code == 503


def test_the_full_app_still_serves_every_gate_route():
    full = set(api.app.openapi()["paths"])
    only = {p for p in gate.gate_app.openapi()["paths"] if p.startswith(("/policy", "/records"))}
    assert only and only <= full


@pytest.mark.parametrize(("flags", "target"), [
    ([], "src.api.main:app"), (["--gate-only"], "src.api.gate:gate_app")])
def test_recura_serve_picks_the_app(monkeypatch, flags, target):
    import uvicorn

    from src.cli import main
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    assert main(["serve", *flags]) == 0
    assert seen["app"] == target


def test_a_bad_database_url_stops_the_gate_at_start_up(tmp_path, monkeypatch):
    monkeypatch.setenv(gate.SHADOW_DB_ENV, f"sqlite:///{tmp_path / 'missing' / 'gate.db'}")
    monkeypatch.setenv(gate.API_KEY_ENV, API_KEY)
    gate._check_log_for.cache_clear()
    with pytest.raises(Exception, match="unable to open database"), TestClient(gate.gate_app):
        pass
    gate._check_log_for.cache_clear()


def test_the_gate_starts_without_a_database_and_says_so(monkeypatch):
    monkeypatch.delenv(gate.SHADOW_DB_ENV, raising=False)
    with TestClient(gate.gate_app) as client:
        assert client.get("/health").json()["records_kept"] is False
