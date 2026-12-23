"""Token binding: only tokens of the allowed OIDC clients get in."""

import httpx
import pytest
from starlette.testclient import TestClient

import main as srv
from oidc_guard import (
    allowed_client_ids,
    check_introspection,
    looks_like_non_access_token,
)

OWN = frozenset({"own-mcp"})


def test_default_is_own_client_only():
    assert allowed_client_ids("own-mcp") == OWN
    assert allowed_client_ids("own-mcp", " ") == OWN


def test_explicit_list_replaces_default():
    assert allowed_client_ids("own-mcp", "a, b,,") == frozenset({"a", "b"})


@pytest.mark.parametrize(
    "data",
    [
        {"active": True, "client_id": "other-app"},  # foreign client
        {"active": True},  # field missing
        {"active": True, "client_id": ""},
        {"active": True, "client_id": ["own-mcp"]},  # wrong type
        {"active": False, "client_id": "own-mcp"},
        {"active": "true", "client_id": "own-mcp"},  # not a real boolean
        {"active": True, "client_id": "own-mcp", "token_use": "refresh_token"},
        ["active"],
        None,
    ],
)
def test_denied(data):
    ok, _ = check_introspection(data, OWN)
    assert ok is False


def test_own_client_accepted():
    assert check_introspection({"active": True, "client_id": "own-mcp"}, OWN) == (True, "ok")
    ok, _ = check_introspection(
        {"active": True, "client_id": "own-mcp", "token_use": "access_token"}, OWN
    )
    assert ok is True


def test_empty_allow_list_denies():
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp"}, frozenset())
    assert ok is False


def test_refresh_token_prefix():
    assert looks_like_non_access_token("authelia_rt_abc")
    assert not looks_like_non_access_token("authelia_at_abc")


# --- wiring: the HTTP gate really uses the check -------------------------------


def _build_app(monkeypatch, api_key, allowed=None):
    """Build the Starlette app of _run_sse without starting a server."""
    monkeypatch.setenv("MCP_API_KEY", api_key)
    monkeypatch.setenv("OIDC_INTROSPECTION_URL", "https://issuer.example/introspect")
    monkeypatch.setenv("OIDC_CLIENT_ID", "own-mcp")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "s3cret")
    monkeypatch.delenv("ALLOW_NO_AUTH", raising=False)
    if allowed is None:
        monkeypatch.delenv("OIDC_ALLOWED_CLIENT_IDS", raising=False)
    else:
        monkeypatch.setenv("OIDC_ALLOWED_CLIENT_IDS", allowed)
    captured = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda a, **kw: captured.setdefault("app", a))
    srv._run_sse()
    return captured["app"]


def _fake_issuer(monkeypatch, responses, seen):
    async def post(self, url, data=None, auth=None, **kw):
        seen.append(dict(data))
        status, body = responses[data["token"]]
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)


ISSUER = {
    "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
    "tok-foreign": (200, {"active": True, "client_id": "photo-app"}),
    "tok-nofield": (200, {"active": True}),
    "tok-inactive": (200, {"active": False}),
    "tok-error": (500, {"active": True, "client_id": "own-mcp"}),
}

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream"}


def _call(client, token, path="/mcp"):
    return client.post(path, json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})


def test_http_gate(monkeypatch):
    app = _build_app(monkeypatch, "static-key-for-tests")
    seen: list[dict] = []
    _fake_issuer(monkeypatch, ISSUER, seen)
    with TestClient(app, base_url="http://localhost") as client:
        assert _call(client, "tok-own").status_code == 200
        assert _call(client, "static-key-for-tests").status_code == 200
        for bad in ("tok-foreign", "tok-nofield", "tok-inactive", "tok-error"):
            for path in ("/mcp", "/sse", "/messages/"):
                assert _call(client, bad, path).status_code == 401, (bad, path)
            foreign = {"Authorization": f"Bearer {bad}"}
            assert client.get("/sse", headers=foreign).status_code == 401, bad
        # refresh tokens never reach the issuer
        before = len(seen)
        assert _call(client, "authelia_rt_xyz").status_code == 401
        assert len(seen) == before
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
    assert all(d.get("token_type_hint") == "access_token" for d in seen)


def test_empty_static_key_never_matches(monkeypatch):
    app = _build_app(monkeypatch, "")
    _fake_issuer(monkeypatch, {**ISSUER, "": (200, {"active": False})}, [])
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
        assert _call(client, "").status_code == 401
        assert _call(client, "tok-own").status_code == 200
        assert _call(client, "tok-foreign").status_code == 401


def test_allow_list_from_env_replaces_own_client(monkeypatch):
    app = _build_app(monkeypatch, "", allowed="photo-app")
    _fake_issuer(monkeypatch, ISSUER, [])
    with TestClient(app, base_url="http://localhost") as client:
        assert _call(client, "tok-foreign").status_code == 200
        assert _call(client, "tok-own").status_code == 401
