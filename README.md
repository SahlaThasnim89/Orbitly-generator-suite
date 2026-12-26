# Orbitly Agent Suite
![Status](https://shields.io)

> **Note:** This project is currently in active development. Core FastAPI voice/text agent studio, Whisper STT, Edge/Piper TTS, tool calling, and document generators are implemented; additional integrations and UI polish are ongoing.


FastAPI app for configuring and testing AI agents, plus a suite of content generators.

The core of the repo is **Voice Agent Studio**: a per-company AI voice agent (text and audio)
that uses tool calling to book appointments, capture leads, take messages, and escalate.
An **FDE assistant** helps configure each company through chat. The same server also
generates meeting audio, TTS, PDF, PPTX, and DOCX assets.

## Features

### AI Agents
- **Configurable voice agent** — per-company system prompt, services, FAQs, hours, and booking rules
- **Text chat and voice turns** — audio is transcribed with Whisper (Groq/OpenAI), replies are spoken with TTS
- **Tool calling** — `book_appointment`, `capture_lead`, `take_message`, escalation
- **FDE onboarding assistant** — chat to create/update a company's agent configuration
- **Call logs** — transcripts, outcomes, and session reset stored in SQLite

### Generators
- **Meeting audio** — multi-speaker transcript → WAV/MP3 with per-speaker voices
- **Text-to-speech** — Edge TTS (default) or local Piper, with voice/rate selection
- **Documents** — PDF, PPTX, and DOCX generators (`generate/{doc_type}`)

### Frontend
- `index.html` — generator dashboard
- `voice_agent.html` — Voice Agent Studio UI

## Tech Stack
- FastAPI + Uvicorn
- [uv](https://docs.astral.sh/uv/) for dependency management
- SQLite for companies, configs, messages, and call logs
- OpenAI-compatible SDK for LLM + STT (Groq, Gemini, OpenAI, Ollama)
- Edge TTS / Piper for speech synthesis
- ffmpeg for audio processing
- Docker for deployment

## Quick Start

```bash
# install dependencies
uv sync

# configure environment
cp .env.example .env
# add GROQ_API_KEY (free tier) or another provider key to .env

# run the server
uv run uvicorn app:app --host 0.0.0.0 --port 8000
```

Open:
- http://localhost:8000 — generator dashboard
- http://localhost:8000/voice_agent.html — Voice Agent Studio

Run tests (no API keys or network needed):

```bash
uv run pytest
```

## Environment Variables

See `.env.example`. The simplest setup is a single `GROQ_API_KEY` (powers LLM, STT, and the agents).

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY` | Groq key for LLM + Whisper STT (recommended) |
| `GEMINI_API_KEY` | Google AI Studio key (LLM only) |
| `OPENAI_API_KEY` | OpenAI key (LLM + Whisper STT) |
| `OLLAMA_BASE_URL` | Local Ollama endpoint |
| `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, `LLM_API_KEY` | Optional LLM overrides |
| `STT_PROVIDER`, `STT_MODEL`, `STT_BASE_URL`, `STT_API_KEY` | Optional STT overrides |
| `DATA_DIR` | SQLite database directory (default `./data`) |
| `PIPER_BIN`, `PIPER_MODEL` | Optional local Piper TTS |

## API Overview

### Generators
- `POST /generate/audio` — upload a transcript text file, optionally `voice_map` JSON
- `POST /generate/pdf` · `POST /generate/pptx` · `POST /generate/docx` — generate documents
- `GET /tts/voices` — list TTS providers and voices
- `POST /tts` — synthesize speech (`text`, `voice`, `provider`, `rate`)

### Voice Agent Studio (`/api`)
- `GET /api/status` — configured LLM/STT/TTS providers
- `GET|POST /api/companies` — list / create companies
- `GET|PUT|DELETE /api/companies/{id}` — company details and agent config
- `GET|DELETE /api/companies/{id}/fde/messages` — FDE chat history
- `POST /api/companies/{id}/fde/chat` — FDE assistant turn
- `POST /api/companies/{id}/agent/chat` — text turn with the company's agent
- `POST /api/companies/{id}/agent/voice` — audio turn with the company's agent
- `POST /api/companies/{id}/agent/reset` — reset a session
- `GET /api/companies/{id}/calls` · `GET /api/calls/{call_id}` — call logs

## Project Structure

```
app.py               FastAPI app, generators, TTS, static frontend
agent_routes.py      Voice Agent Studio API routes (/api)
agent_store.py       SQLite storage: companies, configs, messages, calls
llm_service.py       Provider-agnostic LLM + STT resolution
fde_agent.py         FDE onboarding assistant (config-editing tools)
voice_agent.py       Runtime agent: prompt, tools, text/voice turns
tts_service.py       TTS with Edge/Piper provider fallback
make_audio.py        Multi-speaker transcript to audio
make_cases.py        PDF generator
make_deck.py         PPTX generator
make_specs.py        DOCX generator
assets/              Images, sample docs/audio, and test fixtures
index.html           Generator dashboard
voice_agent.html     Voice Agent Studio UI
tests/               Offline pytest suite
Dockerfile           Python 3.11 + ffmpeg image, port 8000
```

## Docker

```bash
docker build -t orbitly-suite .
docker run -p 8000:8000 --env-file .env orbitly-suite
```

The Docker image excludes `.env`, `data/`, `temp_uploads/`, `*.wav`, and `.venv`. Mount a volume
at `/app/data` if you need SQLite data to persist across redeploys.
