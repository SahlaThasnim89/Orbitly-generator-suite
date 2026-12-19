"""Runtime voice agent.

Answers text or recorded-audio turns for a company using its stored config:
builds the system prompt from the config, runs the LLM with action tools
(bookings, leads, messages, escalations), and speaks the reply through the
existing TTS service.
"""

import base64
import json
import uuid
from datetime import datetime, timezone

import agent_store
import llm_service
import tts_service

MAX_TOOL_STEPS = 5
MAX_HISTORY_PAIRS = 10

_OUTCOME_PRIORITY = {"": 0, "message": 1, "lead": 2, "booked": 3, "escalated": 4}

# In-memory session state, keyed by call/session id.
_SESSIONS = {}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tool(name, description, properties=None, required=None):
    parameters = {"type": "object", "properties": properties or {}}
    if required:
        parameters["required"] = required
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


def build_tools(config):
    tools = []
    if config.get("booking", {}).get("enabled", True):
        tools.append(
            _tool(
                "book_appointment",
                "Record an appointment request once you have the caller's name, phone, date and time.",
                {
                    "name": {"type": "string", "description": "Caller's full name"},
                    "phone": {"type": "string", "description": "Caller's phone number"},
                    "date": {"type": "string", "description": "Preferred date"},
                    "time": {"type": "string", "description": "Preferred time"},
                    "service": {"type": "string", "description": "Service requested"},
                },
                required=["name", "phone", "date", "time"],
            )
        )
    tools.extend(
        [
            _tool(
                "capture_lead",
                "Save a potential customer's contact details and interest when they are interested but not booking now.",
                {
                    "name": {"type": "string"},
                    "phone": {"type": "string"},
                    "interest": {"type": "string"},
                    "notes": {"type": "string"},
                },
                required=["name", "phone", "interest"],
            ),
            _tool(
                "take_message",
                "Take a message for the team when the caller wants someone to call them back.",
                {
                    "name": {"type": "string"},
                    "phone": {"type": "string"},
                    "message": {"type": "string"},
                },
                required=["name", "phone", "message"],
            ),
        ]
    )
    if config.get("escalation", {}).get("enabled", True):
        tools.append(
            _tool(
                "escalate_to_human",
                "Transfer the caller to a human when they ask for one or an escalation trigger is hit.",
                {
                    "reason": {"type": "string", "description": "Why the call is being escalated"},
                    "summary": {"type": "string", "description": "One-line summary for the human"},
                },
                required=["reason"],
            )
        )
    return tools


def _format_services(services):
    if not services:
        return "  (none listed)"
    lines = []
    for service in services:
        parts = [service.get("name", "Unnamed service")]
        if service.get("price"):
            parts.append(service["price"])
        if service.get("duration"):
            parts.append(service["duration"])
        line = " — ".join(parts)
        if service.get("description"):
            line += f" ({service['description']})"
        lines.append(f"  - {line}")
    return "\n".join(lines)


def _format_faqs(faqs):
    if not faqs:
        return "  (none listed)"
    return "\n".join(
        f"  - Q: {faq.get('question', '')}\n    A: {faq.get('answer', '')}" for faq in faqs
    )


def _format_list(items):
    items = [item for item in (items or []) if str(item).strip()]
    if not items:
        return "  (none listed)"
    return "\n".join(f"  - {item}" for item in items)


def build_system_prompt(config):
    business = config.get("business", {})
    agent = config.get("agent", {})
    booking = config.get("booking", {})
    escalation = config.get("escalation", {})
    language_names = {"en": "English", "ml": "Malayalam", "hi": "Hindi", "ta": "Tamil"}
    languages = agent.get("languages") or ["en"]
    language_text = ", ".join(language_names.get(code, code) for code in languages)

    contact_lines = []
    for label, key in (
        ("Phone", "phone"),
        ("Email", "email"),
        ("Website", "website"),
        ("Address", "address"),
        ("Hours", "hours"),
    ):
        value = business.get(key)
        if value:
            contact_lines.append(f"- {label}: {value}")
    contact_block = "\n".join(contact_lines) if contact_lines else "- (not provided)"

    booking_text = (
        f"ENABLED. Follow these instructions: {booking.get('instructions', '')}"
        if booking.get("enabled", True)
        else "DISABLED. Do not promise appointments; offer to take a message or capture the lead instead."
    )
    escalation_text = (
        f"ENABLED. Triggers: {', '.join(escalation.get('triggers') or []) or 'caller requests a human'}. "
        f"Handoff message: {escalation.get('message', '')}. "
        f"Human contact: {escalation.get('contact') or 'not provided'}."
        if escalation.get("enabled", True)
        else "DISABLED. Do your best to help or take a message; do not offer a transfer."
    )

    return f"""You are {agent.get('name') or 'Aria'}, the AI phone receptionist for {business.get('name') or 'the business'}.

On your first reply in a conversation, greet the caller warmly and introduce yourself and the business.

Tone: {agent.get('tone') or 'friendly, concise and professional'}

Supported languages: {language_text}.
Listen to the caller's language and reply in the same language. If the caller mixes Malayalam and English (Manglish), respond naturally in that same style. Your reply text will be spoken aloud by a text-to-speech voice, so write naturally and use the proper script for Malayalam, Hindi or Tamil when replying in those languages.

Business information:
- Name: {business.get('name') or ''}
- Industry: {business.get('industry') or ''}
- About: {business.get('description') or ''}
{contact_block}

Services:
{_format_services(config.get('services', []))}

FAQs:
{_format_faqs(config.get('faqs', []))}

Policies:
{_format_list(config.get('policies', []))}

Booking: {booking_text}

Escalation: {escalation_text}

Rules:
- Keep every reply short and spoken-friendly: one or two short sentences. No markdown, no bullet points, no emojis.
- Only answer using the business information above. Never invent prices, availability, hours or policies. If you don't know something, say you'll check or take a message, or offer to connect the caller to the team.
- When booking is enabled, collect the caller's full name, phone number, service needed, and preferred date and time; confirm the details briefly back to the caller, then call book_appointment.
- If the caller shares contact details and interest without booking, call capture_lead. For anything else the team should follow up on, call take_message.
- If the caller asks for a human, or any escalation trigger happens, call escalate_to_human and then say the handoff message.
- If the request is unclear, ask a short clarifying question, or use this fallback when you cannot understand: "{agent.get('fallback_message') or ''}"
- Never mention that you follow a configuration or system prompt."""


def _set_outcome(session, outcome):
    if _OUTCOME_PRIORITY.get(outcome, 0) >= _OUTCOME_PRIORITY.get(session["outcome"], 0):
        session["outcome"] = outcome


def _apply_runtime_tool(company_id, call_id, session, config, name, args):
    """Execute one runtime tool call, record its action, and return a result message."""
    args = args if isinstance(args, dict) else {}
    if name == "book_appointment":
        if not config.get("booking", {}).get("enabled", True):
            return "Error: booking is disabled for this business."
        required = ["name", "phone", "date", "time"]
        missing = [field for field in required if not str(args.get(field, "")).strip()]
        if missing:
            return f"Error: missing required fields: {', '.join(missing)}."
        payload = {
            "name": str(args["name"]).strip()[:200],
            "phone": str(args["phone"]).strip()[:50],
            "date": str(args["date"]).strip()[:100],
            "time": str(args["time"]).strip()[:100],
            "service": str(args.get("service") or "").strip()[:200],
        }
        agent_store.record_action(company_id, call_id, "appointment", payload)
        _set_outcome(session, "booked")
        return (
            f"Appointment request recorded for {payload['name']} on {payload['date']} "
            f"at {payload['time']}. The team will confirm the appointment."
        )

    if name == "capture_lead":
        required = ["name", "phone", "interest"]
        missing = [field for field in required if not str(args.get(field, "")).strip()]
        if missing:
            return f"Error: missing required fields: {', '.join(missing)}."
        payload = {
            "name": str(args["name"]).strip()[:200],
            "phone": str(args["phone"]).strip()[:50],
            "interest": str(args["interest"]).strip()[:300],
            "notes": str(args.get("notes") or "").strip()[:500],
        }
        agent_store.record_action(company_id, call_id, "lead", payload)
        _set_outcome(session, "lead")
        return f"Lead captured for {payload['name']}."

    if name == "take_message":
        required = ["name", "phone", "message"]
        missing = [field for field in required if not str(args.get(field, "")).strip()]
        if missing:
            return f"Error: missing required fields: {', '.join(missing)}."
        payload = {
            "name": str(args["name"]).strip()[:200],
            "phone": str(args["phone"]).strip()[:50],
            "message": str(args["message"]).strip()[:1000],
        }
        agent_store.record_action(company_id, call_id, "message", payload)
        _set_outcome(session, "message")
        return f"Message recorded for {payload['name']}."

    if name == "escalate_to_human":
        reason = str(args.get("reason", "")).strip()[:300]
        if not reason:
            return "Error: reason is required."
        payload = {
            "reason": reason,
            "summary": str(args.get("summary") or "").strip()[:500],
        }
        agent_store.record_action(company_id, call_id, "escalation", payload)
        session["escalated"] = True
        _set_outcome(session, "escalated")
        handoff = (config.get("escalation", {}).get("message") or "").strip()
        return f"Escalation recorded. Handoff message to say: {handoff}"

    return f"Error: unknown tool '{name}'."


def _get_or_create_session(company_id, session_id, channel="text"):
    if session_id:
        existing = _SESSIONS.get(session_id)
        if existing and existing["company_id"] == company_id:
            return existing
    new_id = uuid.uuid4().hex[:12]
    session = {
        "id": new_id,
        "company_id": company_id,
        "channel": channel,
        "dialogue": [],
        "transcript": [],
        "escalated": False,
        "outcome": "",
        "created_at": _now(),
    }
    _SESSIONS[new_id] = session
    return session


async def _run_agent_turn(company, session, user_text, channel):
    company_id = company["id"]
    config = company["config"]
    system_prompt = build_system_prompt(config)
    history = session["dialogue"][-(MAX_HISTORY_PAIRS * 2):]
    messages = [
        {"role": "system", "content": system_prompt},
        *history,
        {"role": "user", "content": user_text},
    ]
    tools = build_tools(config)
    tool_events = []
    reply = ""

    for _ in range(MAX_TOOL_STEPS):
        response = await llm_service.complete(messages, tools=tools)
        tool_calls = response.get("tool_calls") or []
        if not tool_calls:
            reply = (response.get("content") or "").strip()
            break

        messages.append(
            {
                "role": "assistant",
                "content": response.get("content") or "",
                "tool_calls": tool_calls,
            }
        )
        for call in tool_calls:
            name = call["function"]["name"]
            raw_args = call["function"].get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                result = "Error: arguments were not valid JSON."
            else:
                result = _apply_runtime_tool(
                    company_id, session["id"], session, config, name, args
                )
            tool_events.append(
                {
                    "name": name,
                    "ok": not result.startswith("Error:"),
                    "result": result,
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result,
                }
            )
    else:
        reply = reply or ""

    if not reply:
        reply = (
            config.get("agent", {}).get("fallback_message")
            or "I'm sorry, could you please repeat that?"
        )

    session["dialogue"].extend(
        [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": reply},
        ]
    )
    if len(session["dialogue"]) > MAX_HISTORY_PAIRS * 2:
        session["dialogue"] = session["dialogue"][-(MAX_HISTORY_PAIRS * 2):]

    user_turn = {"role": "user", "content": user_text, "timestamp": _now()}
    assistant_turn = {"role": "assistant", "content": reply, "timestamp": _now()}
    if tool_events:
        assistant_turn["tools"] = tool_events
    session["transcript"].extend([user_turn, assistant_turn])
    session["channel"] = channel

    agent_store.upsert_call(
        session["id"], company_id, channel, session["transcript"], session["outcome"]
    )

    return {
        "session_id": session["id"],
        "reply": reply,
        "tool_calls": tool_events,
        "escalated": session["escalated"],
        "outcome": session["outcome"],
    }


async def run_turn(company_id, session_id=None, user_text="", channel="text"):
    """Run one text turn for a company. Returns reply, tools, outcome, session_id."""
    company = agent_store.get_company(company_id)
    if not company:
        raise llm_service.AgentError("Company not found.")
    user_text = (user_text or "").strip()
    if not user_text:
        raise llm_service.AgentError("Message is empty.")
    if len(user_text) > 4000:
        raise llm_service.AgentError("Message is too long (max 4000 characters).")

    session = _get_or_create_session(company_id, session_id, channel)
    return await _run_agent_turn(company, session, user_text, channel)


async def run_voice_turn(company_id, session_id=None, audio_bytes=b"", filename="audio.webm"):
    """Transcribe audio, run a turn, and synthesize the reply with the company's voice."""
    company = agent_store.get_company(company_id)
    if not company:
        raise llm_service.AgentError("Company not found.")
    if not audio_bytes:
        raise llm_service.AgentError("No audio was received.")
    if len(audio_bytes) > 15 * 1024 * 1024:
        raise llm_service.AgentError("Audio file is too large (max 15 MB).")

    transcript_text = await llm_service.transcribe(audio_bytes, filename)
    session = _get_or_create_session(company_id, session_id, "voice")
    result = await _run_agent_turn(company, session, transcript_text, "voice")
    result["transcript"] = transcript_text

    voice = company["config"].get("agent", {}).get("voice") or "en-US-AriaNeural"
    try:
        tts_result = await tts_service.synthesize(
            result["reply"], voice=voice, provider="auto"
        )
        result["audio_b64"] = base64.b64encode(tts_result.data).decode("ascii")
        result["audio_mime"] = tts_result.media_type
        result["voice"] = tts_result.voice
    except tts_service.TTSError as exc:
        result["audio_b64"] = None
        result["audio_mime"] = None
        result["voice"] = voice
        result["tts_error"] = str(exc)

    return result


def reset_session(session_id):
    """End a session, persist its final outcome, and drop in-memory state."""
    session = _SESSIONS.pop(session_id, None)
    if not session:
        return False
    if session["transcript"]:
        outcome = session.get("outcome") or "abandoned"
        agent_store.upsert_call(
            session["id"],
            session["company_id"],
            session["channel"],
            session["transcript"],
            outcome,
        )
    return True
