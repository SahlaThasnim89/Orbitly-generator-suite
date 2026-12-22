"""Offline tests for the Voice Agent Studio.

LLM/STT/TTS calls are monkeypatched, so no API keys or network are needed.
"""

import json
import os
import sys

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agent_store  # noqa: E402
import fde_agent  # noqa: E402
import llm_service  # noqa: E402
import tts_service  # noqa: E402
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
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    for key in ENV_KEYS:
        monkeypatch.setenv(key, "")
    agent_store.init_db()
    import app as app_module

    test_client = TestClient(app_module.app)
    res = test_client.post(
        "/api/auth/register",
        json={
            "name": "Test User",
            "email": "tester@example.com",
            "password": "password123",
            "accept_privacy": True,
        },
    )
    assert res.status_code == 201, res.text
    test_client.headers.update({"Authorization": "Bearer " + res.json()["access_token"]})
    return test_client


@pytest.fixture(autouse=True)
def clear_sessions():
    voice_agent._SESSIONS.clear()
    yield
    voice_agent._SESSIONS.clear()


def _tool_call(call_id, name, args):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _fake_complete_factory(responses):
    calls = []

    async def fake_complete(messages, tools=None, temperature=0.3):
        calls.append(messages)
        return responses.pop(0)

    return fake_complete, calls


def _new_company(client, name="Smile Dental", industry="Dental clinic"):
    res = client.post("/api/companies", json={"name": name, "industry": industry})
    assert res.status_code == 201
    return res.json()


# ---------------------------------------------------------------------------
# Status + company CRUD/config
# ---------------------------------------------------------------------------

def test_status_reports_unconfigured(client):
    res = client.get("/api/status")
    assert res.status_code == 200
    data = res.json()
    assert data["llm"]["configured"] is False
    assert data["stt"]["configured"] is False
    assert "edge" in data["tts"]["providers"]


def test_company_crud_and_config_editor(client):
    company = _new_company(client)
    cid = company["id"]
    assert company["config"]["business"]["name"] == "Smile Dental"
    assert company["config"]["status"] == "draft"

    listing = client.get("/api/companies").json()
    assert any(item["id"] == cid for item in listing)

    config = company["config"]
    config["business"]["hours"] = "Mon-Sat 9-7"
    config["services"] = [
        {"name": "Consultation", "price": "₹500", "duration": "30 min", "description": ""}
    ]
    config["faqs"] = [{"question": "Do you accept insurance?", "answer": "Yes"}]
    config["agent"]["voice"] = "ml-IN-SobhanaNeural"
    config["status"] = "ready"

    res = client.put(f"/api/companies/{cid}", json={"config": config})
    assert res.status_code == 200
    updated = res.json()["config"]
    assert updated["business"]["hours"] == "Mon-Sat 9-7"
    assert updated["agent"]["voice"] == "ml-IN-SobhanaNeural"
    assert updated["status"] == "ready"

    bad = json.loads(json.dumps(config))
    bad["agent"]["voice"] = "not-a-real-voice"
    res = client.put(f"/api/companies/{cid}", json={"config": bad})
    assert res.status_code == 400
    assert "Invalid voice" in res.json()["detail"]

    assert client.get(f"/api/companies/{cid}").status_code == 200
    assert client.delete(f"/api/companies/{cid}").status_code == 200
    assert client.get(f"/api/companies/{cid}").status_code == 404


# ---------------------------------------------------------------------------
# FDE onboarding agent
# ---------------------------------------------------------------------------

def test_fde_tool_validation():
    config = agent_store.default_config("X", "")
    assert fde_agent.apply_tool(config, "update_agent_settings", {"voice": "nope"}).startswith("Error:")
    assert fde_agent.apply_tool(config, "upsert_service", {}).startswith("Error:")
    assert fde_agent.apply_tool(config, "upsert_faq", {"question": "Q"}).startswith("Error:")
    assert config["agent"]["voice"] == "en-IN-NeerjaNeural"


def test_fde_chat_applies_tools(client, monkeypatch):
    company = _new_company(client)
    cid = company["id"]
    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call(
                    "call_1",
                    "update_business_info",
                    {"hours": "Mon-Sat 9 AM - 7 PM", "phone": "+91 98765 43210"},
                ),
                _tool_call(
                    "call_2",
                    "upsert_service",
                    {"name": "Consultation", "price": "₹500", "duration": "30 min"},
                ),
                _tool_call(
                    "call_3",
                    "upsert_faq",
                    {"question": "Where are you located?", "answer": "MG Road, Kochi"},
                ),
                _tool_call(
                    "call_4",
                    "update_agent_settings",
                    {"voice": "ml-IN-SobhanaNeural", "languages": ["ml", "en"]},
                ),
            ],
        },
        {"role": "assistant", "content": "Saved your clinic details!", "tool_calls": []},
    ]
    fake, calls = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    res = client.post(
        f"/api/companies/{cid}/fde/chat",
        json={
            "message": (
                "We are Smile Dental, open Mon-Sat 9-7, phone +91 98765 43210. "
                "Consultation is ₹500 for 30 min. We're on MG Road, Kochi."
            )
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["reply"] == "Saved your clinic details!"
    assert set(data["tools_used"]) == {
        "update_business_info",
        "upsert_service",
        "upsert_faq",
        "update_agent_settings",
    }
    config = data["config"]
    assert config["business"]["hours"] == "Mon-Sat 9 AM - 7 PM"
    assert config["services"][0]["name"] == "Consultation"
    assert config["faqs"][0]["question"] == "Where are you located?"
    assert config["agent"]["voice"] == "ml-IN-SobhanaNeural"
    assert set(config["agent"]["languages"]) == {"ml", "en"}

    stored = client.get(f"/api/companies/{cid}").json()["config"]
    assert stored["business"]["phone"] == "+91 98765 43210"

    messages = client.get(f"/api/companies/{cid}/fde/messages").json()
    assert [message["role"] for message in messages] == ["user", "assistant"]

    # Next turn includes the saved history in the prompt messages.
    fake2, calls2 = _fake_complete_factory(
        [{"role": "assistant", "content": "Done.", "tool_calls": []}]
    )
    monkeypatch.setattr(llm_service, "complete", fake2)
    res = client.post(
        f"/api/companies/{cid}/fde/chat", json={"message": "Also add a cancellation policy."}
    )
    assert res.status_code == 200
    roles_contents = [(m["role"], m["content"]) for m in calls2[0]]
    assert ("assistant", "Saved your clinic details!") in roles_contents


def test_fde_reset_messages(client, monkeypatch):
    cid = _new_company(client)["id"]
    fake, _ = _fake_complete_factory(
        [{"role": "assistant", "content": "Hello!", "tool_calls": []}]
    )
    monkeypatch.setattr(llm_service, "complete", fake)
    client.post(f"/api/companies/{cid}/fde/chat", json={"message": "Hi"})
    assert len(client.get(f"/api/companies/{cid}/fde/messages").json()) == 2
    assert client.delete(f"/api/companies/{cid}/fde/messages").status_code == 200
    assert client.get(f"/api/companies/{cid}/fde/messages").json() == []


# ---------------------------------------------------------------------------
# Runtime voice agent
# ---------------------------------------------------------------------------

def test_runtime_agent_books_appointment(client, monkeypatch):
    cid = _new_company(client)["id"]
    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call(
                    "c1",
                    "book_appointment",
                    {
                        "name": "Ravi Kumar",
                        "phone": "+91 90000 00000",
                        "date": "2026-12-22",
                        "time": "5 PM",
                        "service": "Consultation",
                    },
                )
            ],
        },
        {
            "role": "assistant",
            "content": "Your appointment is booked for 5 PM on 22 December. Our team will confirm shortly.",
            "tool_calls": [],
        },
    ]
    fake, calls = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    res = client.post(
        f"/api/companies/{cid}/agent/chat",
        json={"message": "Book me for 5 PM on 22 December, I'm Ravi, 9000000000."},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["outcome"] == "booked"
    assert data["tool_calls"][0]["name"] == "book_appointment"
    assert data["tool_calls"][0]["ok"] is True
    session_id = data["session_id"]

    assert calls[0][0]["role"] == "system"
    assert "Smile Dental" in calls[0][0]["content"]

    calls_list = client.get(f"/api/companies/{cid}/calls").json()
    assert len(calls_list) == 1
    assert calls_list[0]["outcome"] == "booked"
    assert calls_list[0]["channel"] == "text"

    detail = client.get(f"/api/calls/{session_id}").json()
    assert detail["actions"][0]["type"] == "appointment"
    assert detail["actions"][0]["payload"]["name"] == "Ravi Kumar"

    reset = client.post(f"/api/companies/{cid}/agent/reset", json={"session_id": session_id})
    assert reset.json()["reset"] is True


def test_runtime_agent_escalation(client, monkeypatch):
    cid = _new_company(client)["id"]
    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call("c1", "escalate_to_human", {"reason": "caller asked for a human"})
            ],
        },
        {
            "role": "assistant",
            "content": "I'll connect you to our team right away.",
            "tool_calls": [],
        },
    ]
    fake, _ = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    res = client.post(
        f"/api/companies/{cid}/agent/chat", json={"message": "I want to talk to a human"}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["escalated"] is True
    assert data["outcome"] == "escalated"
    detail = client.get(f"/api/calls/{data['session_id']}").json()
    assert detail["actions"][0]["type"] == "escalation"


def test_runtime_agent_booking_disabled(client, monkeypatch):
    company = _new_company(client)
    cid = company["id"]
    config = company["config"]
    config["booking"]["enabled"] = False
    client.put(f"/api/companies/{cid}", json={"config": config})

    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call(
                    "c1",
                    "book_appointment",
                    {"name": "Ravi", "phone": "900", "date": "tomorrow", "time": "5 PM"},
                )
            ],
        },
        {
            "role": "assistant",
            "content": "Booking is unavailable, but I can take a message.",
            "tool_calls": [],
        },
    ]
    seen_tools = []

    async def fake_complete(messages, tools=None, temperature=0.3):
        seen_tools.append(json.dumps(tools or []))
        return responses.pop(0)

    monkeypatch.setattr(llm_service, "complete", fake_complete)

    res = client.post(f"/api/companies/{cid}/agent/chat", json={"message": "Book me"})
    assert res.status_code == 200
    data = res.json()
    assert data["tool_calls"][0]["ok"] is False
    assert data["outcome"] == ""
    # The booking tool should not be offered when booking is disabled.
    assert all("book_appointment" not in seen for seen in seen_tools)


def test_agent_chat_without_key_returns_clear_error(client):
    cid = _new_company(client)["id"]
    res = client.post(f"/api/companies/{cid}/agent/chat", json={"message": "Hello"})
    assert res.status_code == 400
    assert "LLM is not configured" in res.json()["detail"]


def test_voice_without_stt_key_errors(client):
    cid = _new_company(client)["id"]
    res = client.post(
        f"/api/companies/{cid}/agent/voice",
        files={"audio": ("recording.webm", b"fake-audio", "audio/webm")},
    )
    assert res.status_code == 400
    assert "Speech-to-text is not configured" in res.json()["detail"]


def test_voice_endpoint_with_mocked_stt_and_tts(client, monkeypatch):
    cid = _new_company(client)["id"]

    async def fake_transcribe(audio_bytes, filename="audio.webm"):
        assert audio_bytes == b"fake-audio-bytes"
        return "What are your timings?"

    async def fake_synthesize(text, voice=None, provider="auto", rate=None):
        assert "clinic" in text.lower()
        return tts_service.TTSResult(b"ID3FAKE", "audio/mpeg", voice or "en-IN-NeerjaNeural", "edge")

    fake_complete, _ = _fake_complete_factory(
        [
            {
                "role": "assistant",
                    "content": "Our clinic is open Monday to Saturday, 9 AM to 6 PM.",
                    "tool_calls": [],
            }
        ]
    )
    monkeypatch.setattr(llm_service, "transcribe", fake_transcribe)
    monkeypatch.setattr(tts_service, "synthesize", fake_synthesize)
    monkeypatch.setattr(llm_service, "complete", fake_complete)

    res = client.post(
        f"/api/companies/{cid}/agent/voice",
        files={"audio": ("recording.webm", b"fake-audio-bytes", "audio/webm")},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["transcript"] == "What are your timings?"
    assert "Our clinic is open Monday to Saturday" in data["reply"]
    assert "AI assistant" in data["reply"] and "transcribed" in data["reply"]
    assert data["audio_b64"] is not None
    assert data["audio_mime"] == "audio/mpeg"
    assert data["voice"] == "en-IN-NeerjaNeural"
