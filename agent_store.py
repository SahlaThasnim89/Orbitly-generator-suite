"""SQLite persistence for the voice agent studio.

Stores companies (each with its own agent config JSON), FDE onboarding chat
messages, call transcripts, and side-effect actions (appointments, leads,
messages, escalations).
"""

import copy
import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import tts_service

HERE = os.path.dirname(os.path.abspath(__file__))
LANGUAGES = ["en", "ml", "hi", "ta"]
CONFIG_STATUSES = ["draft", "ready"]

DEFAULT_AGENT = {
    "name": "Aria",
    "tone": "friendly, warm, concise and professional",
    "languages": ["en", "ml"],
    "voice": "en-IN-NeerjaNeural",
    "greeting": "Hello! Thank you for calling. How can I help you today?",
    "fallback_message": "I'm sorry, I didn't quite catch that. Could you please repeat?",
}

DEFAULT_BOOKING = {
    "enabled": True,
    "instructions": (
        "Collect the caller's full name, phone number, service needed, and preferred "
        "date and time. Tell the caller the team will confirm the appointment via "
        "WhatsApp or phone."
    ),
}

DEFAULT_ESCALATION = {
    "enabled": True,
    "contact": "",
    "triggers": [
        "caller asks for a human",
        "caller is angry or upset",
        "emergency or urgent safety issue",
        "request the agent cannot answer",
    ],
    "message": "I'll connect you to our team right away. One moment please.",
}


class ConfigError(ValueError):
    """Raised when a company config fails validation."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _data_dir():
    return os.environ.get("DATA_DIR") or os.path.join(HERE, "data")


def _db_path():
    return os.path.join(_data_dir(), "orbitly.db")


@contextmanager
def _connect():
    os.makedirs(_data_dir(), exist_ok=True)
    conn = sqlite3.connect(_db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with _connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS companies (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                industry TEXT DEFAULT '',
                config TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fde_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS calls (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                channel TEXT NOT NULL,
                transcript TEXT NOT NULL,
                outcome TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                type TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_fde_company ON fde_messages(company_id, id);
            CREATE INDEX IF NOT EXISTS idx_calls_company ON calls(company_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_actions_call ON actions(call_id);
            """
        )


# ---------------------------------------------------------------------------
# Config schema / normalization
# ---------------------------------------------------------------------------

def default_config(name, industry=""):
    return {
        "business": {
            "name": name or "",
            "industry": industry or "",
            "description": "",
            "phone": "",
            "email": "",
            "website": "",
            "address": "",
            "hours": "",
        },
        "services": [],
        "faqs": [],
        "agent": copy.deepcopy(DEFAULT_AGENT),
        "booking": copy.deepcopy(DEFAULT_BOOKING),
        "escalation": copy.deepcopy(DEFAULT_ESCALATION),
        "policies": [],
        "status": "draft",
    }


def _clean_str(value, limit=2000):
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _clean_str_list(value, limit=100, item_limit=500):
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:limit]:
        text = _clean_str(item, item_limit)
        if text:
            out.append(text)
    return out


def _clean_services(value):
    out = []
    if not isinstance(value, list):
        return out
    for item in value[:50]:
        if not isinstance(item, dict):
            continue
        name = _clean_str(item.get("name"), 200)
        if not name:
            continue
        out.append(
            {
                "name": name,
                "price": _clean_str(item.get("price"), 100),
                "duration": _clean_str(item.get("duration"), 100),
                "description": _clean_str(item.get("description"), 500),
            }
        )
    return out


def _clean_faqs(value):
    out = []
    if not isinstance(value, list):
        return out
    for item in value[:100]:
        if not isinstance(item, dict):
            continue
        question = _clean_str(item.get("question"), 500)
        answer = _clean_str(item.get("answer"), 2000)
        if question and answer:
            out.append({"question": question, "answer": answer})
    return out


def normalize_config(raw, name="", industry=""):
    """Merge a raw config dict onto defaults and validate it.

    Raises ConfigError when a value is invalid (e.g. unknown voice).
    """
    raw = raw if isinstance(raw, dict) else {}
    base = default_config(name, industry)

    biz_raw = raw.get("business") if isinstance(raw.get("business"), dict) else {}
    biz = base["business"]
    for key in biz:
        if key in biz_raw:
            biz[key] = _clean_str(biz_raw[key], 2000)
    if name and not biz.get("name"):
        biz["name"] = name
    if industry and not biz.get("industry"):
        biz["industry"] = industry

    agent_raw = raw.get("agent") if isinstance(raw.get("agent"), dict) else {}
    agent = base["agent"]
    for key in ("name", "tone", "greeting", "fallback_message"):
        if key in agent_raw:
            agent[key] = _clean_str(agent_raw[key], 1000)

    valid_voices = {voice["id"] for voice in tts_service.voice_catalog()}
    if "voice" in agent_raw:
        voice = _clean_str(agent_raw["voice"], 100)
        if voice and voice not in valid_voices:
            raise ConfigError(
                f"Invalid voice '{voice}'. Valid options: {', '.join(sorted(valid_voices))}"
            )
        if voice:
            agent["voice"] = voice

    if "languages" in agent_raw:
        langs = [lang for lang in LANGUAGES if lang in (agent_raw.get("languages") or [])]
        if not langs:
            raise ConfigError("At least one language is required (en, ml, hi, ta).")
        agent["languages"] = langs

    booking_raw = raw.get("booking") if isinstance(raw.get("booking"), dict) else {}
    booking = base["booking"]
    if "enabled" in booking_raw:
        booking["enabled"] = bool(booking_raw["enabled"])
    if "instructions" in booking_raw:
        booking["instructions"] = _clean_str(booking_raw["instructions"], 2000)

    esc_raw = raw.get("escalation") if isinstance(raw.get("escalation"), dict) else {}
    escalation = base["escalation"]
    if "enabled" in esc_raw:
        escalation["enabled"] = bool(esc_raw["enabled"])
    if "contact" in esc_raw:
        escalation["contact"] = _clean_str(esc_raw["contact"], 200)
    if "triggers" in esc_raw:
        escalation["triggers"] = _clean_str_list(esc_raw["triggers"], limit=20, item_limit=200)
    if "message" in esc_raw:
        escalation["message"] = _clean_str(esc_raw["message"], 1000)

    status = raw.get("status", "draft")
    if status not in CONFIG_STATUSES:
        status = "draft"

    return {
        "business": biz,
        "services": _clean_services(raw.get("services")),
        "faqs": _clean_faqs(raw.get("faqs")),
        "agent": agent,
        "booking": booking,
        "escalation": escalation,
        "policies": _clean_str_list(raw.get("policies")),
        "status": status,
    }


# ---------------------------------------------------------------------------
# Companies
# ---------------------------------------------------------------------------

def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:40] or "company"


def _row_to_company(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "industry": row["industry"] or "",
        "config": json.loads(row["config"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_companies():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, name, industry, config, created_at, updated_at "
            "FROM companies ORDER BY updated_at DESC"
        ).fetchall()
    out = []
    for row in rows:
        config = json.loads(row["config"])
        out.append(
            {
                "id": row["id"],
                "name": row["name"],
                "industry": row["industry"] or "",
                "status": config.get("status", "draft"),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
    return out


def get_company(company_id):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
    return _row_to_company(row) if row else None


def create_company(name, industry=""):
    name = _clean_str(name, 120)
    industry = _clean_str(industry, 120)
    if not name:
        raise ConfigError("Company name is required.")
    company_id = f"{slugify(name)}-{uuid.uuid4().hex[:6]}"
    config = default_config(name, industry)
    now = _now()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO companies (id, name, industry, config, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (company_id, name, industry, json.dumps(config), now, now),
        )
    return get_company(company_id)


def update_company(company_id, name=None, industry=None, config=None):
    existing = get_company(company_id)
    if not existing:
        return None

    new_name = _clean_str(name, 120) if name is not None else existing["name"]
    if not new_name:
        new_name = existing["name"]
    new_industry = (
        _clean_str(industry, 120) if industry is not None else existing["industry"]
    )

    if config is not None:
        normalized = normalize_config(config, name=new_name, industry=new_industry)
        new_name = normalized["business"]["name"] or new_name
        new_industry = normalized["business"]["industry"] or new_industry
    else:
        normalized = copy.deepcopy(existing["config"])
        normalized.setdefault("business", {})
        if name is not None:
            normalized["business"]["name"] = new_name
        if industry is not None:
            normalized["business"]["industry"] = new_industry

    now = _now()
    with _connect() as conn:
        conn.execute(
            "UPDATE companies SET name=?, industry=?, config=?, updated_at=? WHERE id=?",
            (new_name, new_industry, json.dumps(normalized), now, company_id),
        )
    return get_company(company_id)


def save_config(company_id, config):
    company = update_company(company_id, config=config)
    return company["config"] if company else None


def delete_company(company_id):
    with _connect() as conn:
        cur = conn.execute("DELETE FROM companies WHERE id=?", (company_id,))
        conn.execute("DELETE FROM fde_messages WHERE company_id=?", (company_id,))
        conn.execute("DELETE FROM actions WHERE company_id=?", (company_id,))
        conn.execute("DELETE FROM calls WHERE company_id=?", (company_id,))
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# FDE onboarding chat messages
# ---------------------------------------------------------------------------

def list_fde_messages(company_id, limit=50):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT role, content, created_at FROM fde_messages "
            "WHERE company_id=? ORDER BY id DESC LIMIT ?",
            (company_id, limit),
        ).fetchall()
    rows.reverse()
    return [
        {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
        for r in rows
    ]


def add_fde_message(company_id, role, content):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO fde_messages (company_id, role, content, created_at) "
            "VALUES (?, ?, ?, ?)",
            (company_id, role, content, _now()),
        )


def clear_fde_messages(company_id):
    with _connect() as conn:
        conn.execute("DELETE FROM fde_messages WHERE company_id=?", (company_id,))


# ---------------------------------------------------------------------------
# Calls + actions
# ---------------------------------------------------------------------------

def upsert_call(call_id, company_id, channel, transcript, outcome=""):
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO calls (id, company_id, channel, transcript, outcome, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                transcript=excluded.transcript,
                outcome=excluded.outcome,
                updated_at=excluded.updated_at
            """,
            (
                call_id,
                company_id,
                channel,
                json.dumps(transcript, ensure_ascii=False),
                outcome or "",
                now,
                now,
            ),
        )


def get_call(call_id):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        if not row:
            return None
        actions = conn.execute(
            "SELECT type, payload, created_at FROM actions WHERE call_id=? ORDER BY id",
            (call_id,),
        ).fetchall()
    return {
        "id": row["id"],
        "company_id": row["company_id"],
        "channel": row["channel"],
        "transcript": json.loads(row["transcript"]),
        "outcome": row["outcome"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "actions": [
            {
                "type": action["type"],
                "payload": json.loads(action["payload"]),
                "created_at": action["created_at"],
            }
            for action in actions
        ],
    }


def list_calls(company_id, limit=50):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, channel, transcript, outcome, created_at, updated_at "
            "FROM calls WHERE company_id=? ORDER BY created_at DESC LIMIT ?",
            (company_id, limit),
        ).fetchall()
    out = []
    for row in rows:
        transcript = json.loads(row["transcript"])
        preview = ""
        for turn in transcript:
            if turn.get("role") == "user":
                preview = (turn.get("content") or "")[:80]
                break
        out.append(
            {
                "id": row["id"],
                "channel": row["channel"],
                "outcome": row["outcome"],
                "preview": preview,
                "turn_count": len(transcript),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
    return out


def record_action(company_id, call_id, action_type, payload):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO actions (company_id, call_id, type, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                company_id,
                call_id,
                action_type,
                json.dumps(payload, ensure_ascii=False),
                _now(),
            ),
        )
