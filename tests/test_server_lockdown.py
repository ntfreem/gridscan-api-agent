"""The test server's access controls: optional API key, CORS origins, and a local-only default host.

Before: no authentication (anyone who could reach the server could chat on the owner's Anthropic
key and read every session), CORS allowed every website, and `python -m` listened on 0.0.0.0."""
import importlib
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

KEY = "test-key-123"


def _server(monkeypatch, **env):
    """A fresh copy of the server module, built with the given environment (CORS is read at import)."""
    for name in ("AGENT_API_KEY", "AGENT_CORS_ORIGINS", "AGENT_HOST"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    import gridscan_agent.test_server as server
    return importlib.reload(server)


@pytest.fixture
def client_for(monkeypatch):
    clients = []

    def make(**env):
        c = TestClient(_server(monkeypatch, **env).app)
        c.__enter__()                      # runs the startup event (creates the agent, no network)
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.__exit__(None, None, None)


def test_without_a_key_the_api_stays_open(client_for):
    c = client_for()
    assert c.get("/api/sessions").status_code == 200


def test_with_a_key_api_calls_need_it(client_for):
    c = client_for(AGENT_API_KEY=KEY)
    assert c.get("/api/sessions").status_code == 401
    assert c.get("/api/sessions", headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.post("/api/chat", json={"message": "hi"}).status_code == 401
    assert c.delete("/api/sessions/x").status_code == 401
    assert c.get("/api/sessions", headers={"X-API-Key": KEY}).status_code == 200


def test_with_a_key_health_and_pages_stay_open(client_for):
    c = client_for(AGENT_API_KEY=KEY)
    assert c.get("/api/health").status_code == 200
    for page in ("/", "/analytics"):
        r = c.get(page)
        assert r.status_code == 200
        # The pages send the key on every API call instead of a bare fetch().
        assert "X-API-Key" in r.text and "fetch('/api" not in r.text


def test_cors_allows_no_other_site_by_default(client_for):
    c = client_for()
    r = c.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_cors_allows_only_listed_origins(client_for):
    c = client_for(AGENT_CORS_ORIGINS="https://app.example, https://ops.example", AGENT_API_KEY=KEY)
    ok = c.get("/api/health", headers={"Origin": "https://app.example"})
    assert ok.headers.get("access-control-allow-origin") == "https://app.example"
    bad = c.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers
    # A browser's preflight for a keyed request succeeds without the key (browsers never send it there).
    pre = c.options("/api/chat", headers={"Origin": "https://ops.example", "Access-Control-Request-Method": "POST",
                                          "Access-Control-Request-Headers": "content-type,x-api-key"})
    assert pre.status_code == 200 and pre.headers.get("access-control-allow-origin") == "https://ops.example"


@pytest.mark.parametrize("env, expected", [({}, "127.0.0.1"), ({"AGENT_HOST": "0.0.0.0"}, "0.0.0.0")])
def test_python_m_binds_to_this_machine_unless_told_otherwise(monkeypatch, env, expected):
    import uvicorn
    server = _server(monkeypatch, **env)
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port: seen.update(host=host, port=port))
    server.main()
    assert seen == {"host": expected, "port": 8099}
