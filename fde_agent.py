"""Forward Deployed Engineer (FDE) onboarding agent.

Interviews a business contact and uses tool calls to fill in that company's
voice-agent configuration: business info, services, FAQs, persona, booking,
escalation and policies.
"""

import json

import agent_store
import llm_service
import tts_service

MAX_TOOL_STEPS = 6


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


def build_tools():
    voice_ids = [voice["id"] for voice in tts_service.voice_catalog()]
    return [
        _tool(
            "update_business_info",
            "Update business details. Provide only the fields you learned new information for.",
            {
                "name": {"type": "string"},
                "industry": {"type": "string"},
                "description": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "website": {"type": "string"},
                "address": {"type": "string"},
                "hours": {"type": "string"},
            },
        ),
        _tool(
            "upsert_service",
            "Add a new service or update an existing one (matched by name).",
            {
                "name": {"type": "string", "description": "Service name"},
                "price": {"type": "string", "description": "Price, e.g. '₹500' or 'Free'"},
                "duration": {"type": "string", "description": "Duration, e.g. '30 minutes'"},
                "description": {"type": "string"},
            },
            required=["name"],
        ),
        _tool(
            "remove_service",
            "Remove a service by name.",
            {"name": {"type": "string"}},
            required=["name"],
        ),
        _tool(
            "upsert_faq",
            "Add a frequently asked question or update the answer for an existing one.",
            {"question": {"type": "string"}, "answer": {"type": "string"}},
            required=["question", "answer"],
        ),
        _tool(
            "remove_faq",
            "Remove an FAQ by its question text.",
            {"question": {"type": "string"}},
            required=["question"],
        ),
        _tool(
            "update_agent_settings",
            "Update the voice agent's persona: name, tone, greeting, fallback message, voice and languages.",
            {
                "name": {"type": "string"},
                "tone": {"type": "string"},
                "greeting": {"type": "string"},
                "fallback_message": {"type": "string"},
                "voice": {"type": "string", "enum": voice_ids},
                "languages": {
                    "type": "array",
                    "items": {"type": "string", "enum": agent_store.LANGUAGES},
                },
            },
        ),
        _tool(
            "update_policies",
            "Replace the full list of business policies (cancellation, refund, privacy, etc.).",
            {
                "policies": {
                    "type": "array",
                    "items": {"type": "string"},
                }
            },
            required=["policies"],
        ),
        _tool(
            "update_booking",
            "Enable/disable appointment booking and set the booking instructions the agent should follow.",
            {
                "enabled": {"type": "boolean"},
                "instructions": {"type": "string"},
            },
            required=["enabled"],
        ),
        _tool(
            "update_escalation",
            "Configure when and how the agent transfers the call to a human.",
            {
                "enabled": {"type": "boolean"},
                "contact": {"type": "string", "description": "Human contact phone/WhatsApp"},
                "triggers": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "message": {
                    "type": "string",
                    "description": "What the agent says before handing over",
                },
            },
            required=["enabled"],
        ),
        _tool(
            "mark_config_ready",
            "Mark the company's voice agent configuration as ready for testing/live use.",
            {},
        ),
    ]


def apply_tool(config, name, args):
    """Mutate `config` in place for a single tool call. Returns a result message."""
    args = args if isinstance(args, dict) else {}

    if name == "update_business_info":
        fields = [
            "name",
            "industry",
            "description",
            "phone",
            "email",
            "website",
            "address",
            "hours",
        ]
        updated = []
        for field in fields:
            if field in args and args[field] is not None:
                config["business"][field] = str(args[field]).strip()[:2000]
                updated.append(field)
        if not updated:
            return "No business fields were provided."
        return "Updated business info: " + ", ".join(updated)

    if name == "upsert_service":
        service_name = str(args.get("name", "")).strip()[:200]
        if not service_name:
            return "Error: service name is required."
        services = config.setdefault("services", [])
        existing = next(
            (
                service
                for service in services
                if service.get("name", "").lower() == service_name.lower()
            ),
            None,
        )
        if existing is None:
            existing = {
                "name": service_name,
                "price": "",
                "duration": "",
                "description": "",
            }
            services.append(existing)
        for field, limit in (("price", 100), ("duration", 100), ("description", 500)):
            if field in args and args[field] is not None:
                existing[field] = str(args[field]).strip()[:limit]
        return (
            f"Saved service '{existing['name']}' "
            f"(price={existing['price'] or 'not set'}, "
            f"duration={existing['duration'] or 'not set'})."
        )

    if name == "remove_service":
        service_name = str(args.get("name", "")).strip().lower()
        services = config.setdefault("services", [])
        remaining = [
            service
            for service in services
            if service.get("name", "").lower() != service_name
        ]
        if len(remaining) == len(services):
            return f"Error: no service named '{args.get('name', '')}'."
        config["services"] = remaining
        return f"Removed service '{args.get('name', '')}'."

    if name == "upsert_faq":
        question = str(args.get("question", "")).strip()[:500]
        answer = str(args.get("answer", "")).strip()[:2000]
        if not question or not answer:
            return "Error: both question and answer are required."
        faqs = config.setdefault("faqs", [])
        existing = next(
            (
                faq
                for faq in faqs
                if faq.get("question", "").strip().lower() == question.lower()
            ),
            None,
        )
        if existing is None:
            existing = {"question": question, "answer": answer}
            faqs.append(existing)
        else:
            existing["answer"] = answer
        return f"Saved FAQ: '{existing['question']}'."

    if name == "remove_faq":
        question = str(args.get("question", "")).strip().lower()
        faqs = config.setdefault("faqs", [])
        remaining = [
            faq
            for faq in faqs
            if faq.get("question", "").strip().lower() != question
        ]
        if len(remaining) == len(faqs):
            return f"Error: no FAQ matching '{args.get('question', '')}'."
        config["faqs"] = remaining
        return f"Removed FAQ '{args.get('question', '')}'."

    if name == "update_agent_settings":
        agent = config.setdefault("agent", {})
        updated = []
        for field in ("name", "tone", "greeting", "fallback_message"):
            if field in args and args[field] is not None:
                agent[field] = str(args[field]).strip()[:1000]
                updated.append(field)
        if "voice" in args and args["voice"]:
            voice = str(args["voice"]).strip()
            valid = {option["id"] for option in tts_service.voice_catalog()}
            if voice not in valid:
                return (
                    f"Error: invalid voice '{voice}'. Valid voices: "
                    f"{', '.join(sorted(valid))}."
                )
            agent["voice"] = voice
            updated.append("voice")
        if "languages" in args and args["languages"] is not None:
            languages = [
                lang
                for lang in agent_store.LANGUAGES
                if lang in (args["languages"] or [])
            ]
            if not languages:
                return "Error: languages must include at least one of: en, ml, hi, ta."
            agent["languages"] = languages
            updated.append("languages")
        if not updated:
            return "No agent settings were provided."
        return "Updated agent settings: " + ", ".join(updated)

    if name == "update_policies":
        policies = args.get("policies")
        if not isinstance(policies, list):
            return "Error: policies must be a list of strings."
        config["policies"] = [
            str(policy).strip()[:500] for policy in policies if str(policy).strip()
        ][:50]
        return f"Saved {len(config['policies'])} policies."

    if name == "update_booking":
        booking = config.setdefault("booking", {})
        if "enabled" in args and args["enabled"] is not None:
            booking["enabled"] = bool(args["enabled"])
        if "instructions" in args and args["instructions"] is not None:
            booking["instructions"] = str(args["instructions"]).strip()[:2000]
        return f"Booking enabled={booking.get('enabled')}."

    if name == "update_escalation":
        escalation = config.setdefault("escalation", {})
        if "enabled" in args and args["enabled"] is not None:
            escalation["enabled"] = bool(args["enabled"])
        if "contact" in args and args["contact"] is not None:
            escalation["contact"] = str(args["contact"]).strip()[:200]
        if "triggers" in args and args["triggers"] is not None:
            if not isinstance(args["triggers"], list):
                return "Error: triggers must be a list of strings."
            escalation["triggers"] = [
                str(trigger).strip()[:200]
                for trigger in args["triggers"]
                if str(trigger).strip()
            ][:20]
        if "message" in args and args["message"] is not None:
            escalation["message"] = str(args["message"]).strip()[:1000]
        return f"Escalation enabled={escalation.get('enabled')}."

    if name == "mark_config_ready":
        config["status"] = "ready"
        return "Config marked as ready."

    return f"Error: unknown tool '{name}'."


def build_system_prompt(company):
    config = company["config"]
    voices = "\n".join(
        f"  - {voice['id']}: {voice['label']}" for voice in tts_service.voice_catalog()
    )
    summary = json.dumps(config, ensure_ascii=False, indent=1)
    return f"""You are the Forward Deployed Engineer (FDE) agent for Orbitly, an AI voice-agent platform for businesses.

Your job is to configure and train the voice agent for "{company['name']}" by interviewing the business contact. The voice agent will answer phone calls for this business.

How to work:
- Be warm, efficient and concise. Ask about one topic at a time; do not overwhelm with long lists.
- Whenever the user gives you a fact, save it immediately with the matching tool. Do not wait until the end.
- If the user pastes a website, FAQ, brochure, menu, price list, or call transcript, extract the structured information and save it with tools.
- Cover these sections over the conversation: business info (name, industry, description, phone, email, website, address, hours), services and prices, FAQs, agent persona (name, greeting, tone, voice, languages), booking rules, escalation rules, policies.
- Voice options (use exact IDs):
{voices}
- Language codes: en (English), ml (Malayalam), hi (Hindi), ta (Tamil).
- Only record facts the user actually gave you. Never invent prices, hours or policies.
- If the user asks to finish or says everything is covered, call mark_config_ready, then give a short summary of what the voice agent will do.
- Respond in the same language the user writes in (English or Malayalam). Keep replies under 120 words.

Current configuration (JSON):
{summary}
"""


async def run_fde_turn(company_id, message):
    """Run one onboarding turn. Returns {reply, tools_used, config}."""
    company = agent_store.get_company(company_id)
    if not company:
        raise llm_service.AgentError("Company not found.")

    message = (message or "").strip()
    if not message:
        raise llm_service.AgentError("Message is empty.")
    if len(message) > 8000:
        raise llm_service.AgentError("Message is too long (max 8000 characters).")

    config = company["config"]
    history = agent_store.list_fde_messages(company_id, limit=30)
    messages = [
        {"role": "system", "content": build_system_prompt(company)},
        *[{"role": item["role"], "content": item["content"]} for item in history],
        {"role": "user", "content": message},
    ]

    tools = build_tools()
    tools_used = []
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
                result = apply_tool(config, name, args)

            if not result.startswith("Error:"):
                saved = agent_store.save_config(company_id, config)
                if saved is not None:
                    config = saved
                tools_used.append(name)

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result,
                }
            )
    else:
        reply = reply or "I saved the latest details. What else would you like to configure?"

    if not reply:
        reply = "Got it — I've saved those details."

    agent_store.add_fde_message(company_id, "user", message)
    agent_store.add_fde_message(company_id, "assistant", reply)

    return {
        "reply": reply,
        "tools_used": list(dict.fromkeys(tools_used)),
        "config": config,
    }
