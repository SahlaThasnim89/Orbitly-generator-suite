"""Provider-agnostic LLM and speech-to-text helpers.

Uses the OpenAI Python SDK against OpenAI-compatible endpoints, so one
implementation covers Groq, Google Gemini, OpenAI, and local Ollama.

Environment:
  GROQ_API_KEY / GEMINI_API_KEY / OPENAI_API_KEY / OLLAMA_BASE_URL
      Pick a provider automatically (priority: groq, gemini, openai, ollama).
  LLM_PROVIDER, LLM_BASE_URL, LLM_MODEL, LLM_API_KEY
      Explicit overrides for the chat model.
  STT_PROVIDER, STT_BASE_URL, STT_MODEL, STT_API_KEY
      Explicit overrides for speech-to-text (OpenAI-compatible
      /audio/transcriptions providers: Groq or OpenAI).
"""

import os

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

PROVIDER_DEFAULTS = {
    "groq": {
        "base_url": GROQ_BASE_URL,
        "model": "llama-3.3-70b-versatile",
        "key_env": "GROQ_API_KEY",
    },
    "gemini": {
        "base_url": GEMINI_BASE_URL,
        "model": "gemini-2.5-flash",
        "key_env": "GEMINI_API_KEY",
    },
    "openai": {
        "base_url": None,
        "model": "gpt-4o-mini",
        "key_env": "OPENAI_API_KEY",
    },
    "ollama": {
        "base_url": "http://localhost:11434/v1",
        "model": "llama3.1",
        "key_env": None,
    },
}


class AgentError(Exception):
    """User-facing error from the LLM/STT layer."""


def _resolve_llm():
    provider = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if not provider:
        if os.environ.get("GROQ_API_KEY"):
            provider = "groq"
        elif os.environ.get("GEMINI_API_KEY"):
            provider = "gemini"
        elif os.environ.get("OPENAI_API_KEY"):
            provider = "openai"
        elif os.environ.get("OLLAMA_BASE_URL"):
            provider = "ollama"
        else:
            return None
    if provider not in PROVIDER_DEFAULTS:
        return None

    defaults = PROVIDER_DEFAULTS[provider]
    key_env = defaults["key_env"]
    api_key = os.environ.get("LLM_API_KEY") or (
        os.environ.get(key_env) if key_env else None
    )
    if provider == "ollama" and not api_key:
        api_key = "ollama"
    if not api_key:
        return None

    base_url = os.environ.get("LLM_BASE_URL") or defaults["base_url"]
    if provider == "ollama" and not os.environ.get("LLM_BASE_URL"):
        base_url = os.environ.get("OLLAMA_BASE_URL") or defaults["base_url"]

    return {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "model": os.environ.get("LLM_MODEL") or defaults["model"],
    }


def _resolve_stt():
    provider = (os.environ.get("STT_PROVIDER") or "").strip().lower()
    if not provider:
        if os.environ.get("STT_API_KEY") or os.environ.get("GROQ_API_KEY"):
            provider = "groq"
        elif os.environ.get("OPENAI_API_KEY"):
            provider = "openai"
        else:
            return None

    if provider == "groq":
        api_key = os.environ.get("STT_API_KEY") or os.environ.get("GROQ_API_KEY")
        base_url = os.environ.get("STT_BASE_URL") or GROQ_BASE_URL
        model = os.environ.get("STT_MODEL") or "whisper-large-v3-turbo"
    elif provider == "openai":
        api_key = os.environ.get("STT_API_KEY") or os.environ.get("OPENAI_API_KEY")
        base_url = os.environ.get("STT_BASE_URL") or None
        model = os.environ.get("STT_MODEL") or "whisper-1"
    else:
        return None

    if not api_key:
        return None
    return {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
    }


def status():
    llm = _resolve_llm()
    stt = _resolve_stt()
    return {
        "llm": {
            "configured": bool(llm),
            "provider": llm["provider"] if llm else None,
            "model": llm["model"] if llm else None,
        },
        "stt": {
            "configured": bool(stt),
            "provider": stt["provider"] if stt else None,
            "model": stt["model"] if stt else None,
        },
    }


async def complete(messages, tools=None, temperature=0.3):
    """Run one chat completion. Returns an OpenAI-style assistant message dict."""
    config = _resolve_llm()
    if not config:
        raise AgentError(
            "LLM is not configured. Add a free GROQ_API_KEY (or GEMINI_API_KEY / "
            "OPENAI_API_KEY / OLLAMA_BASE_URL) to your .env file and restart the server."
        )
    try:
        from openai import AsyncOpenAI
    except ImportError as exc:  # pragma: no cover - dependency is in pyproject
        raise AgentError("The 'openai' package is not installed. Run: uv sync") from exc

    client = AsyncOpenAI(
        api_key=config["api_key"], base_url=config["base_url"], timeout=60.0
    )
    kwargs = {
        "model": config["model"],
        "messages": messages,
        "temperature": temperature,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"

    try:
        response = await client.chat.completions.create(**kwargs)
    except Exception as exc:
        raise AgentError(f"{config['provider']} request failed: {exc}") from exc

    message = response.choices[0].message
    return {
        "role": "assistant",
        "content": message.content,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.function.name,
                    "arguments": call.function.arguments or "{}",
                },
            }
            for call in (message.tool_calls or [])
        ],
    }


async def transcribe(audio_bytes, filename="audio.webm"):
    """Transcribe recorded audio to text via an OpenAI-compatible Whisper endpoint."""
    config = _resolve_stt()
    if not config:
        raise AgentError(
            "Speech-to-text is not configured. Add a free GROQ_API_KEY to your .env "
            "file and restart the server to enable microphone input; text chat still works."
        )
    try:
        from openai import AsyncOpenAI
    except ImportError as exc:  # pragma: no cover - dependency is in pyproject
        raise AgentError("The 'openai' package is not installed. Run: uv sync") from exc

    client = AsyncOpenAI(
        api_key=config["api_key"], base_url=config["base_url"], timeout=90.0
    )
    try:
        result = await client.audio.transcriptions.create(
            model=config["model"], file=(filename, audio_bytes)
        )
    except Exception as exc:
        raise AgentError(f"Transcription failed: {exc}") from exc

    text = (getattr(result, "text", None) or "").strip()
    if not text:
        raise AgentError("I couldn't understand the audio. Please try again.")
    return text
