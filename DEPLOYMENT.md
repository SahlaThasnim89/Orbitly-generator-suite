# Deployment & Security Checklist

What is implemented in the app (auth, tenant isolation, persistence, privacy) and
what you must configure before charging real companies.

## 1. Accounts & multi-tenant isolation

- **Pages open normally without logging in.** A **Login** button sits in the top
  bar; clicking any operation while logged out opens the login/register gate
  automatically and replays the operation after login.
- **Tokens:** login/register/refresh return a short-lived **access token** (JWT,
  default 15 min, sent as `Authorization: Bearer ...`) and a rotating **refresh
  token** (30 days) stored hashed in the database and delivered in an `HttpOnly`,
  `SameSite=Lax` cookie scoped to `/api/auth` (also accepted in JSON bodies for
  API/mobile clients). Refresh rotates and revokes the previous token.
- Endpoints: `POST /api/auth/register`, `/login`, `/refresh`, `/logout`;
  `GET /api/auth/me`; `DELETE /api/auth/account`.
- Passwords are stored as salted **scrypt** hashes.
- Every company, FDE chat, test call, call log and action is scoped to its owner.
  Other accounts get `404` for anything they do not own.
- All API endpoints (`/api/*`, `/tts`, `/tts/voices`, `/generate/*`) require a
  valid access token. Only `/api/auth/*`, `/api/privacy` and static pages are public.
- **Existing data:** the first account created after upgrading claims companies
  that were created before auth existed (so your existing test companies stay yours).
- **Delete account:** `DELETE /api/auth/account` with Bearer token and
  `{"password": "..."}` erases the account, its companies, calls, onboarding
  chats, consent records, refresh tokens and sessions.

## 2. Persistent database

The app uses SQLAlchemy and supports two backends — pick one.

### Option A — SQLite on a persistent volume (simplest)

The Docker image sets `DATA_DIR=/app/data` and declares `VOLUME ["/app/data"]`.

- **Koyeb:** create a Volume (e.g. `orbitly-data`), attach it to the service at
  mount path `/app/data`. Data then survives redeploys and restarts.
- **Render / Fly / VPS:** mount a disk/volume at `/app/data` (or set `DATA_DIR`
  to your mounted path).
- Without a mounted volume, SQLite data is lost when the container is replaced.

### Option B — PostgreSQL (managed, recommended for scale)

1. Create a free Postgres database (Neon, Supabase, Render Postgres, etc.).
2. Set an environment variable on your host:

   ```
   DATABASE_URL=postgresql://user:password@host:5432/dbname?sslmode=require
   ```

   (`postgres://...` URLs are converted automatically.)
3. Restart the service. Tables are created automatically on startup.

The `psycopg` driver is already included in the image.

## 3. Environment variables

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY` | Free key for LLM + Whisper speech-to-text (or use `GEMINI_API_KEY`, `OPENAI_API_KEY`, `OLLAMA_BASE_URL`) |
| `DATABASE_URL` | Optional PostgreSQL URL; defaults to SQLite in `DATA_DIR` |
| `DATA_DIR` | SQLite data directory (Docker default `/app/data`) |
| `CALL_RETENTION_DAYS` | Auto-delete call transcripts/actions older than this (default `30`) |
| `AUTH_SECRET` | Optional signing secret for access tokens (auto-generated and stored in DB if omitted) |
| `ACCESS_TOKEN_MINUTES` | Access token lifetime in minutes (default `15`) |
| `HYBRID_SEARCH` | `1` (default) = BM25 + semantic embeddings fused with RRF; `0` = keyword-only |
| `EMBEDDING_MODEL` | fastembed model (default `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`) |
| `EMBEDDING_CACHE_DIR` | Model cache dir (default `DATA_DIR/models`; keep on the volume to avoid re-downloading) |
| `GUARDRAILS_ENABLED` | `1` (default) enables runtime safety guardrails |
| `MAX_CALL_TURNS` / `MAX_CALL_MINUTES` | Per-call limits before auto-transfer + HITL ticket (defaults `30` / `30`) |
| `AUTH_RATE_LIMIT_PER_MINUTE` | Per-IP login/register limit (default `60`) |
| `CHAT_RATE_LIMIT_PER_MINUTE` / `DAILY_CHAT_LIMIT` | Per-user chat/voice limits (defaults `60`/min, `1000`/day) |
| `UPLOAD_RATE_LIMIT_PER_HOUR` | Per-user document/shadow upload limit (default `30`) |
| `HITL_WEBHOOK_URL` | Optional webhook (JSON POST) notified on every new HITL ticket |
| `SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/`SMTP_PASSWORD`/`SMTP_FROM`/`HITL_NOTIFY_EMAIL` | Optional SMTP email notification for HITL tickets |
| `CORS_ORIGINS` | Optional comma-separated origins if frontend is hosted elsewhere; leave empty for same-origin |

## Guardrails in the app

- **Prompt-injection isolation:** caller messages and document/shadow excerpts are treated as untrusted data (`guardrails.py`), instruction-like text is neutralized, excerpts are wrapped in delimited blocks, and detected injection attempts are logged (`actions.type = "guardrail"`).
- **Harmful requests:** screened before the LLM; blocked with a safe message + HITL ticket, no LLM call.
- **Enforced AI + transcription disclosure:** the first reply of every session is guaranteed in code to disclose AI assistant + transcription.
- **Groundedness check:** money amounts and clock times in a reply must appear in the business config, retrieved excerpts, caller message or tool results; otherwise the answer is replaced with a safe handoff and escalated to HITL.
- **Reply sanitization & leak check:** markdown/links/emoji stripped, length capped, system-prompt leak phrases blocked.
- **PII redaction:** card-like numbers and OTPs are masked in stored call transcripts and shadow transcripts (booking actions keep the phone needed for callback).
- **Call limits:** max turns/minutes auto-escalate with a HITL ticket.
- **Rate limits & quotas:** auth, chat/voice and upload limits (`rate_limit.py`, in-memory; use Redis for multi-worker).
- **Booking race safety:** unique partial index on `(company_id, date, time)` for booked appointments; second concurrent booking is rejected.
- **Security headers + /healthz** in `app.py`.
- **Account security:** change password (`POST /api/auth/change-password`, UI in user dropdown) revokes all other refresh tokens.

> Still external / not included: real telephony (Twilio/Exotel/Plivo), billing/payments, email verification & password reset (needs SMTP), Google Calendar/Outlook OAuth, licensed production TTS, compiled Tailwind build, multi-worker session store (Redis/DB), and real business details in `privacy.html`.

> Hybrid search note: the embedding model (~200 MB) is downloaded once on the first document upload and cached under `DATA_DIR/models`. On Koyeb with a mounted volume it persists; without one, the first upload after a redeploy downloads it again. If the download is unavailable, search automatically falls back to keyword-only BM25.

Copy `.env.example` to `.env` for local development. **Never commit `.env`** (it is
in `.gitignore`).

## 4. Privacy & consent controls (what is in the app)

- `privacy.html` — Privacy Notice & Data Processing Policy (DPDP-aware template).
  **Replace the bracketed contact details before going live.**
- Required consent checkbox on signup; acceptance version + timestamp stored in the
  `consents` table.
- Voice agent prompt includes a mandatory disclosure that it is an AI assistant and
  the call is transcribed.
- Consent notice shown on the Test Call tab.
- Retention: `agent_store.purge_expired_calls()` runs on startup and hourly during
  use; deletes call transcripts/actions older than `CALL_RETENTION_DAYS`.
- User deletion controls: **Delete all call data** in Call Logs, delete company,
  delete account endpoint.
- Audio recordings from microphone tests are transcribed and discarded — never stored.

## 5. Before charging customers — remaining operational items

- Serve over HTTPS with a custom domain (Koyeb provides TLS automatically).
- Keep `.env` values only in the host's secret manager / environment settings.
- Review `privacy.html` with local counsel; fill in contact details and your legal
  entity name; adapt to your jurisdiction (India DPDP Act and any others).
- Add backups for the database (volume snapshots or Postgres backups).
- Consider request rate limiting and billing/usage limits when you open signups.
