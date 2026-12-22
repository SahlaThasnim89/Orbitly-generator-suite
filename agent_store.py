"""Database persistence for Orbitly.

Works with SQLite (default: ``DATA_DIR/orbitly.db``) or PostgreSQL when
``DATABASE_URL`` is set. Stores user accounts, sessions, consent records,
companies + voice-agent configs, FDE chat messages, call transcripts and
side-effect actions (appointments, leads, messages, escalations).
"""

import copy
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    delete,
    event,
    func,
    insert,
    inspect,
    or_,
    select,
    text as sql_text,
    update,
)
from sqlalchemy.exc import IntegrityError

import embedding_service
import rag_service
import tts_service

HERE = os.path.dirname(os.path.abspath(__file__))
LANGUAGES = ["en", "ml", "hi", "ta"]
CONFIG_STATUSES = ["draft", "ready"]
PRIVACY_VERSION = "1.0"
REFRESH_DAYS = 30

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

DEFAULT_BEHAVIOR = {
    "response_style": "brief",
    "escalate_on_ambiguity": True,
}

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULT_CALENDAR = {
    "enabled": True,
    "timezone": "Asia/Kolkata",
    "slot_minutes": 30,
    "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
    "open_time": "09:00",
    "close_time": "18:00",
}

DEFAULT_SHADOW = {"active": False, "started_at": "", "ends_at": ""}


class ConfigError(ValueError):
    """Raised when a company config fails validation."""


# ---------------------------------------------------------------------------
# Database setup (SQLite or PostgreSQL via DATABASE_URL)
# ---------------------------------------------------------------------------

metadata = MetaData()

companies = Table(
    "companies",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("owner_id", String(64), nullable=True, index=True),
    Column("name", String(255), nullable=False),
    Column("industry", String(255), default=""),
    Column("config", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

fde_messages = Table(
    "fde_messages",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("role", String(20), nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

calls = Table(
    "calls",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("channel", String(20), nullable=False),
    Column("transcript", Text, nullable=False),
    Column("outcome", String(40), default=""),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

actions = Table(
    "actions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False),
    Column("call_id", String(64), nullable=False, index=True),
    Column("type", String(40), nullable=False),
    Column("payload", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

users = Table(
    "users",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("name", String(120), nullable=False),
    Column("email", String(255), nullable=False, unique=True),
    Column("password_hash", String(255), nullable=False),
    Column("created_at", String(40), nullable=False),
)

refresh_tokens = Table(
    "refresh_tokens",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("user_id", String(32), nullable=False, index=True),
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
)

app_settings = Table(
    "app_settings",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False),
)

appointments = Table(
    "appointments",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("call_id", String(64), default=""),
    Column("name", String(200), nullable=False),
    Column("phone", String(50), default=""),
    Column("service", String(200), default=""),
    Column("date", String(10), nullable=False),
    Column("time", String(5), nullable=False),
    Column("status", String(20), default="booked"),
    Column("created_at", String(40), nullable=False),
)

hitl_requests = Table(
    "hitl_requests",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("call_id", String(64), default=""),
    Column("reason", String(500), default=""),
    Column("summary", String(1000), default=""),
    Column("status", String(20), default="open"),
    Column("resolution_note", String(1000), default=""),
    Column("created_at", String(40), nullable=False),
    Column("resolved_at", String(40), default=""),
)

shadow_calls = Table(
    "shadow_calls",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("source", String(30), default="text"),
    Column("transcript", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

documents = Table(
    "documents",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("filename", String(255), nullable=False),
    Column("text", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

document_chunks = Table(
    "document_chunks",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", String(64), nullable=False, index=True),
    Column("document_id", Integer, nullable=False, index=True),
    Column("chunk_index", Integer, nullable=False),
    Column("content", Text, nullable=False),
    Column("embedding", Text, nullable=True),
    Column("created_at", String(40), nullable=False),
)

consents = Table(
    "consents",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", String(32), nullable=False, index=True),
    Column("policy_version", String(20), nullable=False),
    Column("accepted_at", String(40), nullable=False),
)

_engine = None
_engine_url = None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _data_dir():
    return os.environ.get("DATA_DIR") or os.path.join(HERE, "data")


def _database_url():
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if url:
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        return url
    db_path = os.path.join(_data_dir(), "orbitly.db")
    return "sqlite:///" + db_path.replace("\\", "/")


def _get_engine():
    global _engine, _engine_url
    url = _database_url()
    if _engine is None or _engine_url != url:
        if _engine is not None:
            _engine.dispose()
        kwargs = {"pool_pre_ping": True}
        is_sqlite = url.startswith("sqlite:")
        if is_sqlite:
            os.makedirs(_data_dir(), exist_ok=True)
            kwargs["connect_args"] = {"check_same_thread": False}
        engine = create_engine(url, **kwargs)
        if is_sqlite:

            @event.listens_for(engine, "connect")
            def _set_sqlite_pragmas(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

        _engine = engine
        _engine_url = url
    return _engine


@contextmanager
def _db():
    engine = _get_engine()
    with engine.begin() as conn:
        yield conn


def _migrate_schema(engine):
    inspector = inspect(engine)
    if "companies" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("companies")}
        if "owner_id" not in columns:
            with engine.begin() as conn:
                conn.execute(
                    sql_text("ALTER TABLE companies ADD COLUMN owner_id VARCHAR(64)")
                )
    if "document_chunks" in inspector.get_table_names():
        chunk_columns = {
            column["name"] for column in inspector.get_columns("document_chunks")
        }
        if "embedding" not in chunk_columns:
            with engine.begin() as conn:
                conn.execute(
                    sql_text("ALTER TABLE document_chunks ADD COLUMN embedding TEXT")
                )
    with engine.begin() as conn:
        conn.execute(
            sql_text(
                "CREATE INDEX IF NOT EXISTS ix_companies_owner_id ON companies (owner_id)"
            )
        )
    try:
        with engine.begin() as conn:
            conn.execute(
                sql_text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_appointments_booked_slot "
                    "ON appointments (company_id, date, time) WHERE status = 'booked'"
                )
            )
    except Exception:
        pass


def init_db():
    engine = _get_engine()
    metadata.create_all(engine)
    _migrate_schema(engine)
    try:
        purge_expired_refresh_tokens()
        _maybe_purge_calls(force=True)
    except Exception:
        pass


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
        "behavior": copy.deepcopy(DEFAULT_BEHAVIOR),
        "calendar": copy.deepcopy(DEFAULT_CALENDAR),
        "shadow": copy.deepcopy(DEFAULT_SHADOW),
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


def _clean_hhmm(value, fallback):
    text = _clean_str(value, 5)
    if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", text):
        return text
    return fallback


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

    behavior_raw = raw.get("behavior") if isinstance(raw.get("behavior"), dict) else {}
    behavior = base["behavior"]
    style = _clean_str(behavior_raw.get("response_style", "brief"), 20).lower()
    if style in ("brief", "detailed"):
        behavior["response_style"] = style
    if "escalate_on_ambiguity" in behavior_raw:
        behavior["escalate_on_ambiguity"] = bool(behavior_raw["escalate_on_ambiguity"])

    calendar_raw = raw.get("calendar") if isinstance(raw.get("calendar"), dict) else {}
    calendar_cfg = base["calendar"]
    if "enabled" in calendar_raw:
        calendar_cfg["enabled"] = bool(calendar_raw["enabled"])
    if calendar_raw.get("timezone"):
        calendar_cfg["timezone"] = _clean_str(calendar_raw["timezone"], 64)
    try:
        slot_minutes = int(calendar_raw.get("slot_minutes", calendar_cfg["slot_minutes"]))
    except (TypeError, ValueError):
        slot_minutes = calendar_cfg["slot_minutes"]
    calendar_cfg["slot_minutes"] = max(5, min(slot_minutes, 240))
    if "days" in calendar_raw and isinstance(calendar_raw.get("days"), list):
        calendar_cfg["days"] = [
            day for day in WEEKDAYS if day in (calendar_raw.get("days") or [])
        ]
    for key in ("open_time", "close_time"):
        if key in calendar_raw:
            calendar_cfg[key] = _clean_hhmm(calendar_raw[key], calendar_cfg[key])
    if calendar_cfg["open_time"] >= calendar_cfg["close_time"]:
        calendar_cfg["open_time"] = DEFAULT_CALENDAR["open_time"]
        calendar_cfg["close_time"] = DEFAULT_CALENDAR["close_time"]

    shadow_raw = raw.get("shadow") if isinstance(raw.get("shadow"), dict) else {}
    shadow = base["shadow"]
    if "active" in shadow_raw:
        shadow["active"] = bool(shadow_raw["active"])
    if "started_at" in shadow_raw:
        shadow["started_at"] = _clean_str(shadow_raw["started_at"], 40)
    if "ends_at" in shadow_raw:
        shadow["ends_at"] = _clean_str(shadow_raw["ends_at"], 40)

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
        "behavior": behavior,
        "calendar": calendar_cfg,
        "shadow": shadow,
        "policies": _clean_str_list(raw.get("policies")),
        "status": status,
    }


# ---------------------------------------------------------------------------
# Companies
# ---------------------------------------------------------------------------

def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:40] or "company"


def _company_dict(row):
    data = row._mapping
    raw = json.loads(data["config"])
    try:
        # Fill in defaults for sections added after the company was created.
        config = normalize_config(raw, name=data["name"], industry=data["industry"] or "")
    except ConfigError:
        config = raw
    return {
        "id": data["id"],
        "owner_id": data["owner_id"],
        "name": data["name"],
        "industry": data["industry"] or "",
        "config": config,
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
    }


def list_companies(owner_id=None):
    stmt = select(companies).order_by(companies.c.updated_at.desc())
    if owner_id is not None:
        stmt = stmt.where(companies.c.owner_id == owner_id)
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    out = []
    for row in rows:
        data = row._mapping
        config = json.loads(data["config"])
        out.append(
            {
                "id": data["id"],
                "name": data["name"],
                "industry": data["industry"] or "",
                "status": config.get("status", "draft"),
                "created_at": data["created_at"],
                "updated_at": data["updated_at"],
            }
        )
    return out


def get_company(company_id, owner_id=None):
    stmt = select(companies).where(companies.c.id == company_id)
    if owner_id is not None:
        stmt = stmt.where(companies.c.owner_id == owner_id)
    with _db() as conn:
        row = conn.execute(stmt).fetchone()
    return _company_dict(row) if row else None


def get_company_for_owner(owner_id):
    if not owner_id:
        return None
    with _db() as conn:
        row = conn.execute(
            select(companies)
            .where(companies.c.owner_id == owner_id)
            .order_by(companies.c.created_at)
            .limit(1)
        ).fetchone()
    return _company_dict(row) if row else None


def create_company(name, industry="", owner_id=None):
    name = _clean_str(name, 120)
    industry = _clean_str(industry, 120)
    if not name:
        raise ConfigError("Company name is required.")
    if owner_id is not None and get_company_for_owner(owner_id) is not None:
        raise ConfigError(
            "Your account already has a company workspace. Update it instead of creating another."
        )
    company_id = f"{slugify(name)}-{uuid.uuid4().hex[:6]}"
    config = default_config(name, industry)
    now = _now()
    with _db() as conn:
        conn.execute(
            insert(companies).values(
                id=company_id,
                owner_id=owner_id,
                name=name,
                industry=industry,
                config=json.dumps(config),
                created_at=now,
                updated_at=now,
            )
        )
    return get_company(company_id)


def update_company(company_id, name=None, industry=None, config=None, owner_id=None):
    existing = get_company(company_id, owner_id=owner_id)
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
    stmt = update(companies).where(companies.c.id == company_id)
    if owner_id is not None:
        stmt = stmt.where(companies.c.owner_id == owner_id)
    with _db() as conn:
        conn.execute(
            stmt.values(
                name=new_name,
                industry=new_industry,
                config=json.dumps(normalized),
                updated_at=now,
            )
        )
    return get_company(company_id, owner_id=owner_id)


def save_config(company_id, config, owner_id=None):
    company = update_company(company_id, config=config, owner_id=owner_id)
    return company["config"] if company else None


def delete_company(company_id, owner_id=None):
    if get_company(company_id, owner_id=owner_id) is None:
        return False
    with _db() as conn:
        conn.execute(delete(fde_messages).where(fde_messages.c.company_id == company_id))
        conn.execute(delete(actions).where(actions.c.company_id == company_id))
        conn.execute(delete(calls).where(calls.c.company_id == company_id))
        conn.execute(delete(appointments).where(appointments.c.company_id == company_id))
        conn.execute(delete(hitl_requests).where(hitl_requests.c.company_id == company_id))
        conn.execute(delete(shadow_calls).where(shadow_calls.c.company_id == company_id))
        conn.execute(delete(document_chunks).where(document_chunks.c.company_id == company_id))
        conn.execute(delete(documents).where(documents.c.company_id == company_id))
        result = conn.execute(delete(companies).where(companies.c.id == company_id))
    return (result.rowcount or 0) > 0


# ---------------------------------------------------------------------------
# FDE onboarding chat messages
# ---------------------------------------------------------------------------

def list_fde_messages(company_id, limit=50):
    stmt = (
        select(fde_messages)
        .where(fde_messages.c.company_id == company_id)
        .order_by(fde_messages.c.id.desc())
        .limit(limit)
    )
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    rows.reverse()
    return [
        {
            "role": row._mapping["role"],
            "content": row._mapping["content"],
            "created_at": row._mapping["created_at"],
        }
        for row in rows
    ]


def add_fde_message(company_id, role, content):
    with _db() as conn:
        conn.execute(
            insert(fde_messages).values(
                company_id=company_id,
                role=role,
                content=content,
                created_at=_now(),
            )
        )


def clear_fde_messages(company_id):
    with _db() as conn:
        conn.execute(delete(fde_messages).where(fde_messages.c.company_id == company_id))


# ---------------------------------------------------------------------------
# Calls + actions
# ---------------------------------------------------------------------------

def _ownership_check(conn, company_id, owner_id):
    if owner_id is None:
        return True
    row = conn.execute(
        select(companies.c.owner_id).where(companies.c.id == company_id)
    ).fetchone()
    return bool(row) and row._mapping["owner_id"] == owner_id


def upsert_call(call_id, company_id, channel, transcript, outcome=""):
    now = _now()
    payload = json.dumps(transcript, ensure_ascii=False)
    with _db() as conn:
        result = conn.execute(
            update(calls)
            .where(calls.c.id == call_id)
            .values(transcript=payload, outcome=outcome or "", updated_at=now)
        )
        if not result.rowcount:
            conn.execute(
                insert(calls).values(
                    id=call_id,
                    company_id=company_id,
                    channel=channel,
                    transcript=payload,
                    outcome=outcome or "",
                    created_at=now,
                    updated_at=now,
                )
            )


def get_call(call_id, owner_id=None):
    with _db() as conn:
        row = conn.execute(select(calls).where(calls.c.id == call_id)).fetchone()
        if not row:
            return None
        data = row._mapping
        if not _ownership_check(conn, data["company_id"], owner_id):
            return None
        action_rows = conn.execute(
            select(actions).where(actions.c.call_id == call_id).order_by(actions.c.id)
        ).fetchall()
    return {
        "id": data["id"],
        "company_id": data["company_id"],
        "channel": data["channel"],
        "transcript": json.loads(data["transcript"]),
        "outcome": data["outcome"],
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
        "actions": [
            {
                "type": action._mapping["type"],
                "payload": json.loads(action._mapping["payload"]),
                "created_at": action._mapping["created_at"],
            }
            for action in action_rows
        ],
    }


def list_calls(company_id, limit=50, owner_id=None):
    if owner_id is not None and get_company(company_id, owner_id=owner_id) is None:
        return []
    _maybe_purge_calls()
    stmt = (
        select(calls)
        .where(calls.c.company_id == company_id)
        .order_by(calls.c.created_at.desc())
        .limit(limit)
    )
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    out = []
    for row in rows:
        data = row._mapping
        transcript = json.loads(data["transcript"])
        preview = ""
        for turn in transcript:
            if turn.get("role") == "user":
                preview = (turn.get("content") or "")[:80]
                break
        out.append(
            {
                "id": data["id"],
                "channel": data["channel"],
                "outcome": data["outcome"],
                "preview": preview,
                "turn_count": len(transcript),
                "created_at": data["created_at"],
                "updated_at": data["updated_at"],
            }
        )
    return out


def record_action(company_id, call_id, action_type, payload):
    with _db() as conn:
        conn.execute(
            insert(actions).values(
                company_id=company_id,
                call_id=call_id,
                type=action_type,
                payload=json.dumps(payload, ensure_ascii=False),
                created_at=_now(),
            )
        )


def delete_calls(company_id, owner_id=None):
    """Delete all call transcripts and actions for a company (user-initiated)."""
    if owner_id is not None and get_company(company_id, owner_id=owner_id) is None:
        return False
    with _db() as conn:
        conn.execute(delete(actions).where(actions.c.company_id == company_id))
        result = conn.execute(delete(calls).where(calls.c.company_id == company_id))
    return True if result is not None else False


# ---------------------------------------------------------------------------
# Retention policy
# ---------------------------------------------------------------------------

def retention_days():
    raw = os.environ.get("CALL_RETENTION_DAYS", "30")
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = 30
    return max(days, 1)


_last_purge = 0.0


def purge_expired_calls(days=None):
    """Delete call transcripts/actions older than the retention window."""
    days = retention_days() if days is None else max(int(days), 1)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with _db() as conn:
        conn.execute(delete(actions).where(actions.c.created_at < cutoff))
        conn.execute(delete(shadow_calls).where(shadow_calls.c.created_at < cutoff))
        conn.execute(delete(hitl_requests).where(hitl_requests.c.created_at < cutoff))
        result = conn.execute(delete(calls).where(calls.c.created_at < cutoff))
    return result.rowcount or 0


def _maybe_purge_calls(force=False):
    global _last_purge
    now = time.monotonic()
    if not force and now - _last_purge < 3600:
        return
    _last_purge = now
    try:
        purge_expired_calls()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Appointments (calendar bookings)
# ---------------------------------------------------------------------------

def create_appointment(company_id, call_id, name, phone, service, date, time):
    now = _now()
    try:
        with _db() as conn:
            result = conn.execute(
                insert(appointments).values(
                    company_id=company_id,
                    call_id=call_id or "",
                    name=name,
                    phone=phone or "",
                    service=service or "",
                    date=date,
                    time=time,
                    status="booked",
                    created_at=now,
                )
            )
            return result.inserted_primary_key[0] if result.inserted_primary_key else -1
    except IntegrityError:
        # The slot was booked concurrently (unique index on company/date/time).
        return None


def get_booked_times(company_id, date):
    with _db() as conn:
        rows = conn.execute(
            select(appointments.c.time)
            .where(appointments.c.company_id == company_id)
            .where(appointments.c.date == date)
            .where(appointments.c.status == "booked")
        ).fetchall()
    return {row._mapping["time"] for row in rows}


def appointment_slot_taken(company_id, date, time):
    with _db() as conn:
        row = conn.execute(
            select(appointments.c.id)
            .where(appointments.c.company_id == company_id)
            .where(appointments.c.date == date)
            .where(appointments.c.time == time)
            .where(appointments.c.status == "booked")
        ).fetchone()
    return row is not None


def list_appointments(company_id, limit=100, owner_id=None):
    if owner_id is not None and get_company(company_id, owner_id=owner_id) is None:
        return []
    stmt = (
        select(appointments)
        .where(appointments.c.company_id == company_id)
        .order_by(appointments.c.date.desc(), appointments.c.time.desc())
        .limit(limit)
    )
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    return [
        {
            "id": row._mapping["id"],
            "call_id": row._mapping["call_id"],
            "name": row._mapping["name"],
            "phone": row._mapping["phone"],
            "service": row._mapping["service"],
            "date": row._mapping["date"],
            "time": row._mapping["time"],
            "status": row._mapping["status"],
            "created_at": row._mapping["created_at"],
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Shadow calls (learn from real / human-handled calls)
# ---------------------------------------------------------------------------

def add_shadow_call(company_id, source, transcript):
    now = _now()
    with _db() as conn:
        result = conn.execute(
            insert(shadow_calls).values(
                company_id=company_id,
                source=source,
                transcript=transcript,
                created_at=now,
            )
        )
        row_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
    return {
        "id": row_id,
        "source": source,
        "transcript": transcript,
        "created_at": now,
    }


def list_shadow_calls(company_id, limit=100):
    stmt = (
        select(shadow_calls)
        .where(shadow_calls.c.company_id == company_id)
        .order_by(shadow_calls.c.id.desc())
        .limit(limit)
    )
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    rows.reverse()
    return [
        {
            "id": row._mapping["id"],
            "source": row._mapping["source"],
            "transcript": row._mapping["transcript"],
            "created_at": row._mapping["created_at"],
        }
        for row in rows
    ]


def count_shadow_calls(company_id):
    with _db() as conn:
        return conn.execute(
            select(func.count())
            .select_from(shadow_calls)
            .where(shadow_calls.c.company_id == company_id)
        ).scalar_one()


def clear_shadow_calls(company_id):
    with _db() as conn:
        conn.execute(delete(shadow_calls).where(shadow_calls.c.company_id == company_id))


# ---------------------------------------------------------------------------
# Uploaded documents + RAG retrieval
# ---------------------------------------------------------------------------

def add_document(company_id, filename, text):
    """Store an uploaded business document, its chunks and their embeddings."""
    chunks = rag_service.chunk_text(text)
    embeddings = embedding_service.embed_texts(chunks) if chunks else []
    now = _now()
    with _db() as conn:
        result = conn.execute(
            insert(documents).values(
                company_id=company_id,
                filename=filename[:255],
                text=text,
                created_at=now,
            )
        )
        doc_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        for index, chunk in enumerate(chunks):
            embedding = embeddings[index] if index < len(embeddings) else None
            conn.execute(
                insert(document_chunks).values(
                    company_id=company_id,
                    document_id=doc_id,
                    chunk_index=index,
                    content=chunk,
                    embedding=json.dumps(embedding) if embedding is not None else None,
                    created_at=now,
                )
            )
    return {"id": doc_id, "filename": filename, "chunks": len(chunks), "created_at": now}


def list_documents(company_id):
    stmt = (
        select(documents.c.id, documents.c.filename, documents.c.created_at)
        .where(documents.c.company_id == company_id)
        .order_by(documents.c.id.desc())
    )
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    return [
        {
            "id": row._mapping["id"],
            "filename": row._mapping["filename"],
            "created_at": row._mapping["created_at"],
        }
        for row in rows
    ]


def search_document_chunks(company_id, query, limit=4):
    """Retrieve the most relevant document chunks for a query (BM25 ranking)."""
    stmt = (
        select(document_chunks, documents.c.filename)
        .join(documents, document_chunks.c.document_id == documents.c.id)
        .where(document_chunks.c.company_id == company_id)
    )
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    chunks = []
    for row in rows:
        data = row._mapping
        embedding = None
        raw_embedding = data["embedding"] if "embedding" in data.keys() else None
        if raw_embedding:
            try:
                embedding = json.loads(raw_embedding)
            except (TypeError, ValueError):
                embedding = None
        chunks.append(
            {
                "document_id": data["document_id"],
                "chunk_index": data["chunk_index"],
                "content": data["content"],
                "filename": data["filename"],
                "embedding": embedding,
            }
        )
    query_vector = embedding_service.embed_query(query)
    return rag_service.hybrid_search(
        query, chunks, query_embedding=query_vector, limit=limit
    )


def delete_documents(company_id):
    with _db() as conn:
        conn.execute(delete(document_chunks).where(document_chunks.c.company_id == company_id))
        conn.execute(delete(documents).where(documents.c.company_id == company_id))
    return True


# ---------------------------------------------------------------------------
# HITL (human-in-the-loop) escalation queue
# ---------------------------------------------------------------------------

def create_hitl_request(company_id, call_id, reason, summary=""):
    now = _now()
    reason = _clean_str(reason, 500)
    summary = _clean_str(summary, 1000)
    with _db() as conn:
        result = conn.execute(
            insert(hitl_requests).values(
                company_id=company_id,
                call_id=call_id or "",
                reason=reason,
                summary=summary,
                status="open",
                resolution_note="",
                created_at=now,
                resolved_at="",
            )
        )
        row_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
    return {
        "id": row_id,
        "company_id": company_id,
        "call_id": call_id or "",
        "reason": reason,
        "summary": summary,
        "status": "open",
        "created_at": now,
    }


def list_hitl_requests(company_id, status=None, limit=100):
    stmt = select(hitl_requests).where(hitl_requests.c.company_id == company_id)
    if status:
        stmt = stmt.where(hitl_requests.c.status == status)
    stmt = stmt.order_by(hitl_requests.c.id.desc()).limit(limit)
    with _db() as conn:
        rows = conn.execute(stmt).fetchall()
    return [
        {
            "id": row._mapping["id"],
            "call_id": row._mapping["call_id"],
            "reason": row._mapping["reason"],
            "summary": row._mapping["summary"],
            "status": row._mapping["status"],
            "resolution_note": row._mapping["resolution_note"],
            "created_at": row._mapping["created_at"],
            "resolved_at": row._mapping["resolved_at"],
        }
        for row in rows
    ]


def get_hitl_request(request_id):
    with _db() as conn:
        row = conn.execute(
            select(hitl_requests).where(hitl_requests.c.id == request_id)
        ).fetchone()
    if not row:
        return None
    data = row._mapping
    return {
        "id": data["id"],
        "company_id": data["company_id"],
        "call_id": data["call_id"],
        "reason": data["reason"],
        "summary": data["summary"],
        "status": data["status"],
        "resolution_note": data["resolution_note"],
        "created_at": data["created_at"],
        "resolved_at": data["resolved_at"],
    }


def resolve_hitl_request(company_id, request_id, note=""):
    with _db() as conn:
        result = conn.execute(
            update(hitl_requests)
            .where(hitl_requests.c.id == request_id)
            .where(hitl_requests.c.company_id == company_id)
            .values(
                status="resolved",
                resolution_note=_clean_str(note, 1000),
                resolved_at=_now(),
            )
        )
    return (result.rowcount or 0) > 0


# ---------------------------------------------------------------------------
# Users, sessions, consent
# ---------------------------------------------------------------------------

def _user_dict(row, include_hash=False):
    data = row._mapping
    out = {
        "id": data["id"],
        "name": data["name"],
        "email": data["email"],
        "created_at": data["created_at"],
    }
    if include_hash:
        out["password_hash"] = data["password_hash"]
    return out


def count_users():
    with _db() as conn:
        return conn.execute(select(func.count()).select_from(users)).scalar_one()


def get_user(user_id):
    with _db() as conn:
        row = conn.execute(select(users).where(users.c.id == user_id)).fetchone()
    return _user_dict(row) if row else None


def get_user_by_email(email):
    with _db() as conn:
        row = conn.execute(select(users).where(users.c.email == email)).fetchone()
    return _user_dict(row, include_hash=True) if row else None


def create_user(name, email, password_hash):
    user_id = uuid.uuid4().hex[:12]
    try:
        with _db() as conn:
            conn.execute(
                insert(users).values(
                    id=user_id,
                    name=name,
                    email=email,
                    password_hash=password_hash,
                    created_at=_now(),
                )
            )
    except IntegrityError as exc:
        raise ValueError("An account with this email already exists.") from exc
    return get_user(user_id)


def claim_orphan_companies(user_id):
    """Assign companies created before auth existed to the first user."""
    with _db() as conn:
        result = conn.execute(
            update(companies)
            .where(or_(companies.c.owner_id.is_(None), companies.c.owner_id == ""))
            .values(owner_id=user_id)
        )
    return result.rowcount or 0


def create_refresh_token(user_id, token_hash, days=REFRESH_DAYS):
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=days)
    with _db() as conn:
        conn.execute(
            insert(refresh_tokens).values(
                token_hash=token_hash,
                user_id=user_id,
                created_at=now.isoformat(timespec="seconds"),
                expires_at=expires.isoformat(timespec="seconds"),
            )
        )


def get_refresh_token_user(token_hash):
    """Return the user id for a valid, unexpired refresh token (else None)."""
    now_iso = _now()
    with _db() as conn:
        row = conn.execute(
            select(refresh_tokens).where(refresh_tokens.c.token_hash == token_hash)
        ).fetchone()
        if not row:
            return None
        data = row._mapping
        if data["expires_at"] <= now_iso:
            conn.execute(
                delete(refresh_tokens).where(refresh_tokens.c.token_hash == token_hash)
            )
            return None
        return data["user_id"]


def update_user_password(user_id, password_hash):
    with _db() as conn:
        conn.execute(
            update(users).where(users.c.id == user_id).values(password_hash=password_hash)
        )


def delete_refresh_tokens_for_user(user_id):
    with _db() as conn:
        conn.execute(delete(refresh_tokens).where(refresh_tokens.c.user_id == user_id))


def delete_refresh_token(token_hash):
    with _db() as conn:
        conn.execute(
            delete(refresh_tokens).where(refresh_tokens.c.token_hash == token_hash)
        )


def purge_expired_refresh_tokens():
    with _db() as conn:
        conn.execute(delete(refresh_tokens).where(refresh_tokens.c.expires_at <= _now()))


def get_or_create_setting(key, default_factory):
    """Read a persisted setting, creating it with default_factory() if missing."""
    with _db() as conn:
        row = conn.execute(
            select(app_settings).where(app_settings.c.key == key)
        ).fetchone()
    if row:
        return row._mapping["value"]
    value = default_factory()
    try:
        with _db() as conn:
            conn.execute(insert(app_settings).values(key=key, value=value))
    except IntegrityError:
        with _db() as conn:
            row = conn.execute(
                select(app_settings).where(app_settings.c.key == key)
            ).fetchone()
            return row._mapping["value"]
    return value


def record_consent(user_id, policy_version=PRIVACY_VERSION):
    with _db() as conn:
        conn.execute(
            insert(consents).values(
                user_id=user_id,
                policy_version=policy_version,
                accepted_at=_now(),
            )
        )


def list_consents(user_id):
    with _db() as conn:
        rows = conn.execute(
            select(consents).where(consents.c.user_id == user_id).order_by(consents.c.id)
        ).fetchall()
    return [
        {
            "policy_version": row._mapping["policy_version"],
            "accepted_at": row._mapping["accepted_at"],
        }
        for row in rows
    ]


def delete_account(user_id):
    """Erase a user, their company, calls, chat history, consent and tokens."""
    with _db() as conn:
        company_ids = [
            row._mapping["id"]
            for row in conn.execute(
                select(companies.c.id).where(companies.c.owner_id == user_id)
            ).fetchall()
        ]
        if company_ids:
            conn.execute(delete(fde_messages).where(fde_messages.c.company_id.in_(company_ids)))
            conn.execute(delete(actions).where(actions.c.company_id.in_(company_ids)))
            conn.execute(delete(calls).where(calls.c.company_id.in_(company_ids)))
            conn.execute(delete(appointments).where(appointments.c.company_id.in_(company_ids)))
            conn.execute(delete(hitl_requests).where(hitl_requests.c.company_id.in_(company_ids)))
            conn.execute(delete(shadow_calls).where(shadow_calls.c.company_id.in_(company_ids)))
            conn.execute(delete(document_chunks).where(document_chunks.c.company_id.in_(company_ids)))
            conn.execute(delete(documents).where(documents.c.company_id.in_(company_ids)))
            conn.execute(delete(companies).where(companies.c.id.in_(company_ids)))
        conn.execute(delete(refresh_tokens).where(refresh_tokens.c.user_id == user_id))
        conn.execute(delete(consents).where(consents.c.user_id == user_id))
        conn.execute(delete(users).where(users.c.id == user_id))
    return True
