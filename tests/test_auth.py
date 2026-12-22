"""Tests for auth, multi-tenant isolation, privacy consent, and retention."""

import base64
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agent_store  # noqa: E402
import llm_service  # noqa: E402
import voice_agent  # noqa: E402

ENV_KEYS = [
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "OLLAMA_BASE_URL",
    "LLM_PROVIDER",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_API_KEY",
    "STT_PROVIDER",
    "STT_API_KEY",
    "STT_BASE_URL",
    "STT_MODEL",
    "DATABASE_URL",
    "CORS_ORIGINS",
    "CALL_RETENTION_DAYS",
    "AUTH_SECRET",
    "ACCESS_TOKEN_MINUTES",
]


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    for key in ENV_KEYS:
        monkeypatch.setenv(key, "")
    agent_store.init_db()
    import app as app_module

    return TestClient(app_module.app)


@pytest.fixture(autouse=True)
def clear_sessions():
    voice_agent._SESSIONS.clear()
    yield
    voice_agent._SESSIONS.clear()


def _register(client, email="user@example.com", name="Test User", password="password123", accept=True):
    res = client.post(
        "/api/auth/register",
        json={
            "name": name,
            "email": email,
            "password": password,
            "accept_privacy": accept,
        },
    )
    if res.status_code == 201:
        client.headers["Authorization"] = "Bearer " + res.json()["access_token"]
    return res


def test_register_validation_and_consent(app_client):
    base = {"name": "Ann", "email": "ann@example.com", "password": "password123"}
    assert app_client.post(
        "/api/auth/register", json={**base, "accept_privacy": False}
    ).status_code == 400
    assert _register(app_client, email="not-an-email", accept=True).status_code == 400
    assert _register(app_client, email="short@example.com", password="short", accept=True).status_code == 400

    res = _register(app_client, email="ann@example.com", name="Ann")
    assert res.status_code == 201
    payload = res.json()
    user = payload["user"]
    assert user["email"] == "ann@example.com"
    assert "password" not in user and "password_hash" not in user
    assert payload["access_token"]
    assert payload["refresh_token"]
    assert payload["token_type"] == "bearer"
    assert payload["expires_in"] > 0

    duplicate = _register(app_client, email="ANN@example.com", name="Ann 2")
    assert duplicate.status_code == 409

    consents = agent_store.list_consents(user["id"])
    assert len(consents) == 1
    assert consents[0]["policy_version"] == agent_store.PRIVACY_VERSION


def test_login_logout_and_refresh_flow(app_client):
    assert _register(app_client, email="bob@example.com", name="Bob").status_code == 201
    me = app_client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["name"] == "Bob"

    # Logout revokes the refresh token and clears the cookie.
    assert app_client.post("/api/auth/logout").status_code == 200
    app_client.headers.pop("Authorization", None)
    assert app_client.get("/api/auth/me").status_code == 401
    assert app_client.post("/api/auth/refresh").status_code == 401

    bad = app_client.post(
        "/api/auth/login", json={"email": "bob@example.com", "password": "wrongpass"}
    )
    assert bad.status_code == 401

    ok = app_client.post(
        "/api/auth/login", json={"email": "BOB@example.com", "password": "password123"}
    )
    assert ok.status_code == 200
    tokens = ok.json()
    assert tokens["user"]["email"] == "bob@example.com"
    assert tokens["access_token"] and tokens["refresh_token"]
    app_client.headers["Authorization"] = "Bearer " + tokens["access_token"]
    assert app_client.get("/api/auth/me").status_code == 200

    # Refresh rotates tokens: the new refresh token works, the old one is rejected.
    old_refresh = tokens["refresh_token"]
    refreshed = app_client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
    assert refreshed.status_code == 200
    new_tokens = refreshed.json()
    assert new_tokens["refresh_token"] != old_refresh
    assert new_tokens["access_token"]
    replay = app_client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
    assert replay.status_code == 401

    # Cookie-based refresh also works (cookie is set by the refresh response).
    cookie_refresh = app_client.post("/api/auth/refresh")
    assert cookie_refresh.status_code == 200


def test_protected_endpoints_require_auth(app_client):
    checks = [
        ("get", "/api/companies", {}),
        ("post", "/api/companies", {"json": {"name": "X"}}),
        ("get", "/api/status", {}),
        ("get", "/tts/voices", {}),
        ("post", "/tts", {"json": {"text": "hi"}}),
        (
            "post",
            "/generate/audio",
            {"files": {"file": ("t.txt", b"[00:00] A: hi", "text/plain")}},
        ),
        ("get", "/api/calls/nope", {}),
    ]
    for method, path, kwargs in checks:
        res = getattr(app_client, method)(path, **kwargs)
        assert res.status_code == 401, (method, path, res.status_code)
    # Public endpoints stay open.
    assert app_client.get("/api/privacy").status_code == 200
    assert app_client.get("/api/auth/me").status_code == 401


def test_multi_tenant_isolation(app_client, monkeypatch):
    assert _register(app_client, email="alice@example.com", name="Alice").status_code == 201
    cid = app_client.post("/api/companies", json={"name": "Alice Co"}).json()["id"]

    import app as app_module

    other = TestClient(app_module.app)
    assert _register(other, email="bob@example.com", name="Bob").status_code == 201

    assert other.get("/api/companies").json() == []
    assert other.get(f"/api/companies/{cid}").status_code == 404
    assert other.put(f"/api/companies/{cid}", json={"name": "Hijack"}).status_code == 404
    assert other.delete(f"/api/companies/{cid}").status_code == 404
    assert other.get(f"/api/companies/{cid}/calls").status_code == 404
    assert other.delete(f"/api/companies/{cid}/calls").status_code == 404
    assert other.get(f"/api/companies/{cid}/fde/messages").status_code == 404
    assert other.post(f"/api/companies/{cid}/fde/chat", json={"message": "hi"}).status_code == 404

    async def fake_complete(messages, tools=None, temperature=0.3):
        return {
            "role": "assistant",
            "content": "Hello, this is Aria, an AI assistant. This call is transcribed.",
            "tool_calls": [],
        }

    monkeypatch.setattr(llm_service, "complete", fake_complete)
    res = app_client.post(f"/api/companies/{cid}/agent/chat", json={"message": "Hi"})
    assert res.status_code == 200
    call_id = res.json()["session_id"]
    assert app_client.get(f"/api/calls/{call_id}").status_code == 200
    assert other.get(f"/api/calls/{call_id}").status_code == 404


def test_first_user_claims_orphan_companies(app_client):
    orphan = agent_store.create_company("Legacy Co")
    assert orphan["owner_id"] is None
    assert _register(app_client, email="first@example.com", name="First").status_code == 201
    names = [company["name"] for company in app_client.get("/api/companies").json()]
    assert "Legacy Co" in names
    assert app_client.get(f"/api/companies/{orphan['id']}").status_code == 200

    import app as app_module

    other = TestClient(app_module.app)
    assert _register(other, email="second@example.com", name="Second").status_code == 201
    assert other.get(f"/api/companies/{orphan['id']}").status_code == 404


def test_retention_purge_and_delete_calls(app_client):
    assert _register(app_client, email="r@example.com").status_code == 201
    cid = app_client.post("/api/companies", json={"name": "Retention Co"}).json()["id"]
    old_ts = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds")
    now_ts = agent_store._now()

    agent_store.upsert_call(
        "old-call",
        cid,
        "text",
        [{"role": "user", "content": "old", "timestamp": old_ts}],
        outcome="message",
    )
    agent_store.record_action(cid, "old-call", "message", {"name": "Old"})
    agent_store.upsert_call(
        "new-call",
        cid,
        "text",
        [{"role": "user", "content": "new", "timestamp": now_ts}],
        outcome="message",
    )
    with agent_store._db() as conn:
        conn.execute(
            agent_store.update(agent_store.calls)
            .where(agent_store.calls.c.id == "old-call")
            .values(created_at=old_ts)
        )
        conn.execute(
            agent_store.update(agent_store.actions)
            .where(agent_store.actions.c.call_id == "old-call")
            .values(created_at=old_ts)
        )

    removed = agent_store.purge_expired_calls()
    assert removed >= 1
    assert agent_store.get_call("old-call") is None
    assert agent_store.get_call("new-call") is not None

    res = app_client.delete(f"/api/companies/{cid}/calls")
    assert res.status_code == 200
    assert app_client.get(f"/api/companies/{cid}/calls").json() == []
    assert agent_store.get_call("new-call") is None


def test_account_delete_removes_data(app_client):
    assert _register(app_client, email="del@example.com", name="Del").status_code == 201
    cid = app_client.post("/api/companies", json={"name": "Delete Co"}).json()["id"]
    agent_store.upsert_call(
        "c-del", cid, "text", [{"role": "user", "content": "hi"}], outcome=""
    )

    wrong = app_client.request("DELETE", "/api/auth/account", json={"password": "nope"})
    assert wrong.status_code == 401

    res = app_client.request("DELETE", "/api/auth/account", json={"password": "password123"})
    assert res.status_code == 200
    assert app_client.get("/api/auth/me").status_code == 401
    assert agent_store.get_company(cid) is None
    assert agent_store.get_call("c-del") is None


def _encrypt_password(client, password):
    jwk = client.get("/api/auth/public-key").json()
    assert jwk["kty"] == "RSA"
    assert jwk["alg"] == "RSA-OAEP-256"
    e = int.from_bytes(base64.urlsafe_b64decode(jwk["e"] + "=" * (-len(jwk["e"]) % 4)), "big")
    n = int.from_bytes(base64.urlsafe_b64decode(jwk["n"] + "=" * (-len(jwk["n"]) % 4)), "big")
    public_key = rsa.RSAPublicNumbers(e, n).public_key()
    encrypted = public_key.encrypt(
        password.encode("utf-8"),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return base64.b64encode(encrypted).decode("ascii")


def test_register_and_login_with_encrypted_password(app_client):
    enc = _encrypt_password(app_client, "password123")
    res = app_client.post(
        "/api/auth/register",
        json={
            "name": "Enc User",
            "email": "enc@example.com",
            "password_enc": enc,
            "accept_privacy": True,
        },
    )
    assert res.status_code == 201, res.text
    payload = res.json()
    assert "password123" not in res.text
    assert "password_enc" not in payload and "password" not in payload
    app_client.headers["Authorization"] = "Bearer " + payload["access_token"]

    stored = agent_store.get_user_by_email("enc@example.com")
    assert stored["password_hash"].startswith("scrypt$")
    assert "password123" not in stored["password_hash"]

    app_client.post("/api/auth/logout")
    app_client.headers.pop("Authorization", None)

    enc2 = _encrypt_password(app_client, "password123")
    assert enc2 != enc  # OAEP uses randomized padding
    login = app_client.post(
        "/api/auth/login", json={"email": "enc@example.com", "password_enc": enc2}
    )
    assert login.status_code == 200
    assert "password123" not in login.text

    bad = app_client.post(
        "/api/auth/login", json={"email": "enc@example.com", "password_enc": "AAAA"}
    )
    assert bad.status_code == 400

    missing = app_client.post("/api/auth/login", json={"email": "enc@example.com"})
    assert missing.status_code == 400


def test_privacy_endpoint_and_retention_setting(app_client, monkeypatch):
    data = app_client.get("/api/privacy").json()
    assert data["version"] == agent_store.PRIVACY_VERSION
    assert data["retention_days"] == 30
    assert data["notice_url"] == "/privacy.html"
    monkeypatch.setenv("CALL_RETENTION_DAYS", "7")
    assert app_client.get("/api/privacy").json()["retention_days"] == 7


def test_agent_prompt_includes_ai_disclosure():
    config = agent_store.default_config("Clinic", "Health")
    prompt = voice_agent.build_system_prompt(config)
    assert "AI assistant" in prompt
    assert "transcribed" in prompt
