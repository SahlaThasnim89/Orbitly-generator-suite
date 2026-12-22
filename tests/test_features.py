"""Tests for single-company workspaces, FDE uploads, shadow learning, calendar slots, HITL."""

import io
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

import pytest
from docx import Document
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agent_store  # noqa: E402
import calendar_service  # noqa: E402
import document_loader  # noqa: E402
import fde_agent  # noqa: E402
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
    "HYBRID_SEARCH",
    "EMBEDDING_MODEL",
    "EMBEDDING_CACHE_DIR",
]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    for key in ENV_KEYS:
        monkeypatch.setenv(key, "")
    # Keep unit tests offline: hybrid embeddings are patched explicitly in their tests.
    monkeypatch.setenv("HYBRID_SEARCH", "0")
    agent_store.init_db()
    import app as app_module

    test_client = TestClient(app_module.app)
    res = test_client.post(
        "/api/auth/register",
        json={
            "name": "Feature Tester",
            "email": "features@example.com",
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
    assert res.status_code == 201, res.text
    return res.json()


def _future_open_date(days_ahead=3):
    day = date.today() + timedelta(days=days_ahead)
    while day.weekday() == 6:  # Sunday is closed by default
        day += timedelta(days=1)
    return day


def _docx_bytes(text):
    document = Document()
    document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# One company per user
# ---------------------------------------------------------------------------

def test_one_company_per_user(client):
    first = _new_company(client)
    second = client.post("/api/companies", json={"name": "Second Co"})
    assert second.status_code == 400
    assert "already has a company" in second.json()["detail"]
    assert len(client.get("/api/companies").json()) == 1
    assert first["id"]


# ---------------------------------------------------------------------------
# Config schema: behavior + calendar
# ---------------------------------------------------------------------------

def test_behavior_and_calendar_config_roundtrip(client):
    company = _new_company(client)
    cid = company["id"]
    config = company["config"]
    assert config["behavior"]["response_style"] == "brief"
    assert config["behavior"]["escalate_on_ambiguity"] is True
    assert config["calendar"]["slot_minutes"] == 30
    assert config["calendar"]["days"] == ["mon", "tue", "wed", "thu", "fri", "sat"]

    config["behavior"] = {"response_style": "detailed", "escalate_on_ambiguity": False}
    config["calendar"] = {
        "enabled": True,
        "timezone": "Asia/Kolkata",
        "slot_minutes": 45,
        "days": ["mon", "wed", "fri"],
        "open_time": "10:00",
        "close_time": "17:00",
    }
    res = client.put(f"/api/companies/{cid}", json={"config": config})
    assert res.status_code == 200
    saved = res.json()["config"]
    assert saved["behavior"] == {"response_style": "detailed", "escalate_on_ambiguity": False}
    assert saved["calendar"]["slot_minutes"] == 45
    assert saved["calendar"]["days"] == ["mon", "wed", "fri"]
    assert saved["calendar"]["open_time"] == "10:00"


def test_fde_behavior_and_calendar_tools():
    config = agent_store.default_config("Clinic", "Health")
    assert fde_agent.apply_tool(
        config, "update_behavior", {"response_style": "detailed", "escalate_on_ambiguity": False}
    ).startswith("Updated behavior")
    assert config["behavior"]["response_style"] == "detailed"
    assert config["behavior"]["escalate_on_ambiguity"] is False
    assert fde_agent.apply_tool(config, "update_behavior", {"response_style": "loud"}).startswith("Error:")

    result = fde_agent.apply_tool(
        config,
        "update_calendar",
        {"slot_minutes": 20, "open_time": "08:30", "close_time": "16:00", "days": ["mon", "sat"]},
    )
    assert result.startswith("Updated calendar")
    assert config["calendar"]["slot_minutes"] == 20
    assert config["calendar"]["open_time"] == "08:30"
    assert config["calendar"]["days"] == ["mon", "sat"]
    assert fde_agent.apply_tool(config, "update_calendar", {"open_time": "6pm"}).startswith("Error:")
    assert fde_agent.apply_tool(
        config, "update_calendar", {"open_time": "18:00", "close_time": "09:00"}
    ).startswith("Error:")


# ---------------------------------------------------------------------------
# Document loading + FDE upload
# ---------------------------------------------------------------------------

def test_document_loader_txt_and_docx():
    assert document_loader.extract_text("notes.txt", b"Open Mon-Sat 9-5") == "Open Mon-Sat 9-5"
    docx_text = document_loader.extract_text("info.docx", _docx_bytes("Consultation is Rs 500"))
    assert "Consultation is Rs 500" in docx_text
    with pytest.raises(ValueError):
        document_loader.extract_text("bad.exe", b"MZ")
    with pytest.raises(ValueError):
        document_loader.extract_text("empty.txt", b"")


def test_fde_document_upload(client, monkeypatch):
    cid = _new_company(client)["id"]
    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call("c1", "upsert_service", {"name": "Consultation", "price": "₹500"}),
                _tool_call("c2", "upsert_faq", {"question": "Do you do braces?", "answer": "Yes"}),
            ],
        },
        {"role": "assistant", "content": "Learned from the document.", "tool_calls": []},
    ]
    fake, calls = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    res = client.post(
        f"/api/companies/{cid}/fde/upload",
        files={
            "file": (
                "price-list.txt",
                "Consultation ₹500. Braces available. Open Mon-Sat.".encode("utf-8"),
                "text/plain",
            )
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["reply"] == "Learned from the document."
    assert set(data["tools_used"]) == {"upsert_service", "upsert_faq"}
    assert data["config"]["services"][0]["name"] == "Consultation"
    # The document content was sent to the LLM.
    user_message = next(m["content"] for m in calls[0] if m["role"] == "user")
    assert "Braces available" in user_message
    # Chat history stores a short label instead of the whole document.
    messages = client.get(f"/api/companies/{cid}/fde/messages").json()
    assert messages[0]["content"] == "Uploaded document: price-list.txt"

    # Unsupported file yields 400.
    bad = client.post(
        f"/api/companies/{cid}/fde/upload",
        files={"file": ("x.exe", b"MZ", "application/octet-stream")},
    )
    assert bad.status_code == 400


# ---------------------------------------------------------------------------
# Shadow mode
# ---------------------------------------------------------------------------

def test_shadow_mode_flow(client, monkeypatch):
    cid = _new_company(client)["id"]

    started = client.post(f"/api/companies/{cid}/shadow/start", json={"days": 5})
    assert started.status_code == 200
    shadow_cfg = started.json()["shadow"]
    assert shadow_cfg["active"] is True
    assert shadow_cfg["started_at"] and shadow_cfg["ends_at"]

    added = client.post(
        f"/api/companies/{cid}/shadow/calls",
        data={"text": "Caller: Do you take evening appointments? Human: Yes, until 7 PM."},
    )
    assert added.status_code == 200
    assert added.json()["count"] == 1

    added_file = client.post(
        f"/api/companies/{cid}/shadow/calls",
        files={
            "file": (
                "call.txt",
                "Caller: How much is a cleaning? Human: It is ₹800.".encode("utf-8"),
                "text/plain",
            )
        },
    )
    assert added_file.status_code == 200
    assert added_file.json()["count"] == 2

    listing = client.get(f"/api/companies/{cid}/shadow").json()
    assert listing["count"] == 2
    assert len(listing["calls"]) == 2
    assert listing["shadow"]["active"] is True

    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call("s1", "upsert_faq", {"question": "How much is a cleaning?", "answer": "₹800"}),
                _tool_call("s2", "update_calendar", {"close_time": "19:00"}),
            ],
        },
        {"role": "assistant", "content": "Added evening hours and cleaning FAQ.", "tool_calls": []},
    ]
    fake, calls = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    analyzed = client.post(f"/api/companies/{cid}/shadow/analyze")
    assert analyzed.status_code == 200, analyzed.text
    data = analyzed.json()
    assert data["reply"] == "Added evening hours and cleaning FAQ."
    assert set(data["tools_used"]) == {"upsert_faq", "update_calendar"}
    assert data["config"]["calendar"]["close_time"] == "19:00"
    assert any(faq["question"] == "How much is a cleaning?" for faq in data["config"]["faqs"])
    shadow_user_message = next(m["content"] for m in calls[0] if m["role"] == "user")
    assert "Do you take evening appointments" in shadow_user_message

    cleared = client.delete(f"/api/companies/{cid}/shadow/calls")
    assert cleared.status_code == 200
    assert client.get(f"/api/companies/{cid}/shadow").json()["count"] == 0

    stopped = client.post(f"/api/companies/{cid}/shadow/stop")
    assert stopped.json()["shadow"]["active"] is False

    empty = client.post(f"/api/companies/{cid}/shadow/analyze")
    assert empty.status_code == 400


# ---------------------------------------------------------------------------
# Calendar slots + runtime booking
# ---------------------------------------------------------------------------

def test_calendar_service_slots():
    config = agent_store.default_config("Clinic", "Health")
    # 2030-01-07 is a Monday; 2030-01-06 is a Sunday.
    monday = date(2030, 1, 7)
    sunday = date(2030, 1, 6)
    now = datetime(2030, 1, 7, 8, 0)
    slots = calendar_service.slots_for_date(config, monday, set(), now=now)
    assert slots[0] == "09:00"
    assert slots[-1] == "17:30"
    assert len(slots) == 18
    assert calendar_service.slots_for_date(config, sunday, set(), now=now) == []

    booked = {"09:00", "10:00"}
    available = calendar_service.slots_for_date(config, monday, booked, now=now)
    assert "09:00" not in available
    assert "10:00" not in available
    assert len(available) == 16

    # Past slots on today are excluded.
    slots_now = calendar_service.slots_for_date(
        config, monday, set(), now=datetime(2030, 1, 7, 12, 15)
    )
    assert slots_now[0] == "12:30"

    assert calendar_service.parse_clock("5 PM") == "17:00"
    assert calendar_service.parse_clock("5:30pm") == "17:30"
    assert calendar_service.parse_clock("17:00") == "17:00"
    assert calendar_service.parse_clock("noon") is None
    assert calendar_service.parse_date("today", config) == calendar_service.today_for_company(config)


def test_runtime_checks_slots_and_books(client, monkeypatch):
    cid = _new_company(client)["id"]
    target = _future_open_date()
    date_iso = target.isoformat()

    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call("c1", "check_available_slots", {"date": date_iso})],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call(
                    "c2",
                    "book_appointment",
                    {
                        "name": "Ravi Kumar",
                        "phone": "+91 90000 00000",
                        "date": date_iso,
                        "time": "5 PM",
                        "service": "Consultation",
                    },
                )
            ],
        },
        {
            "role": "assistant",
            "content": "Booked for 5 PM. Our team will see you then.",
            "tool_calls": [],
        },
    ]
    fake, calls = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    res = client.post(
        f"/api/companies/{cid}/agent/chat",
        json={"message": f"Book me for 5 PM on {date_iso}"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["outcome"] == "booked"
    assert [tool["name"] for tool in data["tool_calls"]] == [
        "check_available_slots",
        "book_appointment",
    ]
    assert all(tool["ok"] for tool in data["tool_calls"])
    # Prompt includes real schedule info.
    system_prompt = calls[0][0]["content"]
    assert "check_available_slots" in system_prompt
    assert "Schedule:" in system_prompt

    appointments = client.get(f"/api/companies/{cid}/appointments").json()
    assert len(appointments) == 1
    assert appointments[0]["name"] == "Ravi Kumar"
    assert appointments[0]["date"] == date_iso
    assert appointments[0]["time"] == "17:00"
    assert appointments[0]["status"] == "booked"

    # Booking the same slot again is rejected.
    responses2 = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call(
                    "c3",
                    "book_appointment",
                    {
                        "name": "Second Caller",
                        "phone": "+91 91111 11111",
                        "date": date_iso,
                        "time": "17:00",
                        "service": "Consultation",
                    },
                )
            ],
        },
        {"role": "assistant", "content": "That slot is taken; 5:30 PM is free.", "tool_calls": []},
    ]
    fake2, _ = _fake_complete_factory(responses2)
    monkeypatch.setattr(llm_service, "complete", fake2)
    second = client.post(
        f"/api/companies/{cid}/agent/chat",
        json={"message": f"Book me at 5 PM on {date_iso}"},
    )
    assert second.status_code == 200
    assert second.json()["tool_calls"][0]["ok"] is False
    assert len(client.get(f"/api/companies/{cid}/appointments").json()) == 1


# ---------------------------------------------------------------------------
# HITL queue
# ---------------------------------------------------------------------------

def test_rag_chunking_and_ranking():
    import rag_service

    chunks = rag_service.chunk_text("A" * 300 + ". " + "B" * 300 + ".", size=150, overlap=30)
    assert len(chunks) >= 3
    ranked = rag_service.rank_chunks(
        "valet parking behind the building",
        [
            {"content": "No parking available here", "filename": "a.txt"},
            {"content": "We offer valet parking behind the building", "filename": "b.txt"},
            {"content": "Consultation fee is 500", "filename": "c.txt"},
        ],
        limit=2,
    )
    assert ranked[0]["filename"] == "b.txt"
    assert "parking" in ranked[0]["content"]
    assert rag_service.rank_chunks("", [{"content": "x"}]) == []
    assert "b.txt" in rag_service.format_context(ranked)


def test_hybrid_search_fuses_keyword_and_semantic(client, monkeypatch):
    import embedding_service
    import rag_service

    # 1) Pure RRF check: semantic hit finds "parking" even when the query uses "vehicle"
    #    (no keyword overlap).
    chunks = [
        {
            "document_id": 1,
            "chunk_index": 0,
            "content": "Parking is behind the building",
            "filename": "a.pdf",
            "embedding": [1.0, 0.0],
        },
        {
            "document_id": 1,
            "chunk_index": 1,
            "content": "Consultation fee is Rs 500",
            "filename": "a.pdf",
            "embedding": [0.0, 1.0],
        },
    ]
    fused = rag_service.hybrid_search("vehicle", chunks, query_embedding=[1.0, 0.0], limit=2)
    assert fused[0]["chunk_index"] == 0
    assert fused[0]["semantic_rank"] == 1
    assert rag_service.cosine_similarity([1.0, 0.0], [1.0, 0.0]) == 1.0
    keyword_only = rag_service.hybrid_search("consultation", chunks, query_embedding=None, limit=2)
    assert keyword_only[0]["chunk_index"] == 1

    # 2) End-to-end with patched embeddings: stored embeddings + query embedding.
    monkeypatch.setenv("HYBRID_SEARCH", "1")

    def fake_embed_texts(texts):
        return [
            [1.0, 0.0] if "parking" in text.lower() else [0.0, 1.0] for text in texts
        ]

    def fake_embed_query(text):
        return [1.0, 0.0] if "vehicle" in text.lower() else None

    monkeypatch.setattr(embedding_service, "embed_texts", fake_embed_texts)
    monkeypatch.setattr(embedding_service, "embed_query", fake_embed_query)

    cid = _new_company(client)["id"]
    fde_fake, _ = _fake_complete_factory(
        [{"role": "assistant", "content": "Saved.", "tool_calls": []}]
    )
    monkeypatch.setattr(llm_service, "complete", fde_fake)
    res = client.post(
        f"/api/companies/{cid}/fde/upload",
        files={
            "file": (
                "info.txt",
                b"Parking is behind the building. Consultation fee is Rs 500.",
                "text/plain",
            )
        },
    )
    assert res.status_code == 200
    results = agent_store.search_document_chunks(cid, "vehicle", limit=2)
    assert results and results[0]["semantic_rank"] == 1
    assert "Parking" in results[0]["content"]


def test_uploaded_document_powers_voice_agent_rag(client, monkeypatch):
    cid = _new_company(client)["id"]
    fde_fake, _ = _fake_complete_factory(
        [{"role": "assistant", "content": "Saved the document details.", "tool_calls": []}]
    )
    monkeypatch.setattr(llm_service, "complete", fde_fake)
    res = client.post(
        f"/api/companies/{cid}/fde/upload",
        files={
            "file": (
                "faq.txt",
                b"Parking is available behind the building on MG Road. Consultations cost Rs 500.",
                "text/plain",
            )
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["document"]["chunks"] >= 1
    docs = client.get(f"/api/companies/{cid}/documents").json()
    assert len(docs) == 1 and docs[0]["filename"] == "faq.txt"

    captured = {}

    async def fake_complete(messages, tools=None, temperature=0.3):
        captured["messages"] = messages
        captured["tools"] = tools or []
        return {
            "role": "assistant",
            "content": "Yes, parking is available behind the building on MG Road.",
            "tool_calls": [],
        }

    monkeypatch.setattr(llm_service, "complete", fake_complete)
    answer = client.post(f"/api/companies/{cid}/agent/chat", json={"message": "Is there parking?"})
    assert answer.status_code == 200
    system_prompt = captured["messages"][0]["content"]
    assert "faq.txt" in system_prompt
    assert "Parking is available behind the building" in system_prompt
    tool_names = [tool["function"]["name"] for tool in captured["tools"]]
    assert "search_documents" in tool_names

    # ReAct path: agent calls search_documents for a detail not in the injected excerpt.
    tool_fake, _ = _fake_complete_factory(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("r1", "search_documents", {"query": "consultation cost"})],
            },
            {"role": "assistant", "content": "A consultation costs Rs 500.", "tool_calls": []},
        ]
    )
    monkeypatch.setattr(llm_service, "complete", tool_fake)
    res = client.post(
        f"/api/companies/{cid}/agent/chat", json={"message": "How much is a consultation?"}
    )
    assert res.status_code == 200
    tool_result = res.json()["tool_calls"][0]
    assert tool_result["name"] == "search_documents"
    assert tool_result["ok"] is True
    assert "Consultations cost Rs 500" in tool_result["result"]

    assert client.delete(f"/api/companies/{cid}/documents").status_code == 200
    assert client.get(f"/api/companies/{cid}/documents").json() == []


def test_hitl_escalation_queue(client, monkeypatch):
    cid = _new_company(client)["id"]
    responses = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call(
                    "e1",
                    "escalate_to_human",
                    {"reason": "caller is angry", "summary": "Billing dispute on invoice"},
                )
            ],
        },
        {"role": "assistant", "content": "I'll connect you to our team right away.", "tool_calls": []},
    ]
    fake, _ = _fake_complete_factory(responses)
    monkeypatch.setattr(llm_service, "complete", fake)

    res = client.post(
        f"/api/companies/{cid}/agent/chat", json={"message": "I want to talk to a person"}
    )
    assert res.status_code == 200
    assert res.json()["escalated"] is True

    queue = client.get(f"/api/companies/{cid}/hitl").json()
    assert len(queue) == 1
    ticket = queue[0]
    assert ticket["status"] == "open"
    assert ticket["reason"] == "caller is angry"
    assert ticket["summary"] == "Billing dispute on invoice"

    # Another account cannot resolve this ticket.
    import app as app_module

    other = TestClient(app_module.app)
    reg = other.post(
        "/api/auth/register",
        json={
            "name": "Other",
            "email": "other@example.com",
            "password": "password123",
            "accept_privacy": True,
        },
    )
    other.headers.update({"Authorization": "Bearer " + reg.json()["access_token"]})
    assert other.post(f"/api/hitl/{ticket['id']}/resolve", json={"note": "x"}).status_code == 404

    resolved = client.post(
        f"/api/hitl/{ticket['id']}/resolve", json={"note": "Called back and fixed"}
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["resolution_note"] == "Called back and fixed"
    assert client.get(f"/api/companies/{cid}/hitl", params={"status": "open"}).json() == []


def test_runtime_prompt_respects_behavior(client):
    company = _new_company(client)
    config = company["config"]
    config["behavior"] = {"response_style": "detailed", "escalate_on_ambiguity": False}
    client.put(f"/api/companies/{company['id']}", json={"config": config})
    prompt = voice_agent.build_system_prompt(company["config"])
    assert "two to four short sentences" in prompt
    assert "Escalate on ambiguity: OFF" in prompt
