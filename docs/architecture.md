# Architecture

## Overview

Five containers, one database, and no microservices beyond what LiveKit needs. There is one agent (not a multi-agent system).

```mermaid
flowchart LR
    subgraph Browser
        FE[React SPA<br/>livekit-client]
    end
    subgraph docker compose
        API[FastAPI backend<br/>auth · sessions · admin · internal API · purge job]
        LK[LiveKit Server<br/>WebRTC SFU]
        AG[Agent worker<br/>LiveKit Agents + Sarvam pipeline]
        DB[(PostgreSQL 16<br/>+ pgvector)]
    end
    SV[(Sarvam<br/>STT · LLM · TTS)]
    OAI[(OpenAI<br/>Embeddings)]
    G[(Google OAuth)]

    FE -- HTTPS JSON + cookie --> API
    FE -- WebRTC audio --> LK
    API -- room + dispatch (server SDK) --> LK
    LK -- job dispatch --> AG
    AG -- audio --> LK
    AG -- audio in · text · audio out --> SV
    AG -- /internal/v1 + token --> API
    API -- SQL --> DB
    API -- embeddings --> OAI
    API -- OIDC --> G
    EV[Eval runner<br/>text mode] -. same agent + tools .-> API
```

## Technology choices

| Layer | Choice | Why |
|---|---|---|
| Voice transport | **LiveKit Server** (self-hosted `livekit/livekit-server`, dev mode) | Open source WebRTC SFU that runs in one container. It handles NAT, jitter and echo cancellation in the browser SDK, and pairs natively with LiveKit Agents |
| Agent runtime | **LiveKit Agents (Python)** | Handles job dispatch, turn detection and interruptions, runs the STT → LLM → TTS pipeline, supports function tools, emits session events (transcripts, metrics), and includes a test harness for text-mode evals |
| Speech-to-text | **Sarvam `STTRealtime`** (`saaras:v3-realtime`, `en-IN`; `SARVAM_STT_MODEL`, `SARVAM_LANGUAGE`) | Streaming Indian-English and Hinglish recognition. Sarvam's own voice-activity detection also decides when the caller's turn ends (`turn_detection="stt"`), so no local VAD model is needed |
| LLM | **Sarvam `LLM`** (`sarvam-105b`, temperature 0.3; `SARVAM_LLM_MODEL`) | OpenAI-compatible chat completions tuned for Indian languages, with tool calling for the seven tools (D10b) |
| Text-to-speech | **Sarvam `TTS`** (`bulbul:v3`, speaker `priya`, `en-IN`; `SARVAM_TTS_MODEL`, `SARVAM_TTS_SPEAKER`, `SARVAM_TTS_PACE`) | Natural Indian voices. Its language is fixed per session, so it shares `SARVAM_LANGUAGE` with speech-to-text |
| Embeddings | `text-embedding-3-small` (1536-d) | Cheap and good enough for about 40 FAQ entries |
| Retrieval | **pgvector** in the same Postgres | No extra vector DB. Cosine search over about 40 rows is trivial |
| Backend | **FastAPI** + Pydantic v2 + SQLAlchemy 2 (async) + Alembic + asyncpg | Typed contracts, OpenAPI out of the box, and the same language as the agent |
| Auth | Google OIDC (authorization code + state + nonce + PKCE S256) implemented with httpx + PyJWT[crypto] (id_token verified against Google's JWKS), argon2-cffi, JWT session in an httpOnly cookie | Standard and small, and testable with a mocked Google. No external identity provider needed |
| Rate limiting | In-process sliding-window limiter (login, register) + DB checks for call quotas | One backend instance, so no Redis needed |
| Background jobs | asyncio periodic task started in the FastAPI lifespan (hourly purge and expiry sweep) | No Celery or Redis for two cron-like jobs |
| Frontend | **React + Vite + TypeScript** (strict), React Router, `@livekit/components-react`, plain CSS | Quick to build. LiveKit components give the audio visualiser and agent state |
| Database | **PostgreSQL 16** (`pgvector/pgvector:pg16`) | Relational integrity for leads and sessions, JSONB for trace payloads, and vectors in one engine |
| Packaging | Docker Compose. pip + `pyproject.toml` for Python, npm (lockfile committed) for the frontend | D11. Fewest extra tools |
| Observability | Structured JSON logs (`structlog`), trace events in the DB, LiveKit Agents metrics → `metrics` trace events | Admin UI *is* the trace viewer. No OTel collector or Grafana in the MVP |
| Testing | pytest (+ httpx AsyncClient, a real Postgres), TypeScript strict type-check for the SPA, LiveKit Agents text mode + rule checks + LLM judge for evals | See [testing.md](testing.md) |

### What we deliberately leave out
- **LangChain / LlamaIndex.** Retrieval is one SQL query and the agent loop belongs to LiveKit Agents. A framework would add abstraction and nothing else.
- **MCP.** There is one agent with seven in-process tools and no external tool consumers. An MCP server is easy to add later if other agents need the catalog or KB.
- **Multi-agent / handoffs.** One sales agent with a well-structured prompt covers every scenario, and a single agent is easier to evaluate.
- **Redis, a message queue, separate vector DB, Kubernetes.** None is needed at about 20 concurrent calls.

## Components

### Backend (`backend/`)
Modules: `auth`, `users`, `call_sessions`, `catalog`, `knowledge`, `eligibility`, `leads`, `admin`, `internal`, `retention`, `redaction`.

- **Public API** `/api/v1/*`: cookie auth. Used by the SPA.
- **Internal API** `/internal/v1/*`: `X-Internal-Token` auth (constant-time compare). Used by the agent worker and the eval runner only. Locally the backend port is published, so the token is the only gate; in a deployment, put `/internal` behind a private network.
- **Domain rules live here**: eligibility rules, callback window validation, phone normalisation, dedupe, redaction and status transitions. The agent's tools are thin clients, so the rules hold even if the model misbehaves.

### Agent worker (`agent/`)
One `Agent` class, `NivaraSalesAgent`:
- **Instructions**: `ai/prompts/sales_agent.md`. Persona, AI disclosure, conversation stages (greet → discover → recommend → explain → handle objections → close), the objection playbook, grounding rules, prohibited data and tone. The prompt is versioned and its version is recorded per session.
- **Tools** (each one is a call to the internal API):

| Tool | Args | Returns |
|---|---|---|
| `update_customer_profile` | any NeedsProfile fields | merged profile |
| `recommend_cards` | (uses the stored profile) optional `priority` | ranked list of `{slug, name, score, reasons[]}` (rules-based scorer in the backend) |
| `get_card_details` | `slug` | the card's quotable facts (fees + GST note, waiver, finance charge, rewards, benefits, eligibility). Catalog fetched once per call from `GET /internal/v1/cards` and cached |
| `check_eligibility` | `slug` (uses the profile) | `{status: likely_eligible \| likely_ineligible \| insufficient_info, unmet[], missing[], notes[], alternatives[], disclaimer}` |
| `search_knowledge_base` | `query`, optional `card_slug` | top-3 `{id, question, answer, score}` with `score ≥ KB_MIN_SCORE`, else empty |
| `create_lead` | `lead_type, full_name, phone, city, consent_confirmed, summary, card_slug?, callback_date?` (YYYY-MM-DD), `callback_time?` (HH:MM IST), `callback_duration_minutes?` | `{reference, reference_spoken, outcome: created \| updated, next_steps}`, or a tool error with the problem `code` (`consent_required`, `invalid_phone`, `unknown_card`, `invalid_callback_window` + spoken suggested slots) |
| `end_call` | none | ends the session after the final utterance |

- **Event hooks**: transcript items, tool calls and results, agent state changes and per-turn latency are buffered and flushed to `/internal/v1/sessions/{id}/events` every 2 s and when the call ends.
- **Call end handling**: every way a call ends (caller leaves, `end_call`, time cap, unrecoverable model error) goes through one `request_end()`. The entrypoint then flushes events and posts the final status and usage *before* calling `ctx.shutdown()`. Shutdown callbacks are only a fallback, because LiveKit Agents 1.9 skips them when the session's own close raises, as it can after a model connection or auth error. Sarvam's realtime STT socket doesn't reconnect after a failure, so a dropped STT connection ends the call as `error`.
- **Timers**: 9-minute warning (`session.generate_reply` with an instruction) and a 10-minute hard stop.
- **Disconnects (FR-CALL-6)**: a deliberate leave (tab closed, End pressed) closes the session at once. Any other disconnect (network drop) starts a 30 s grace timer that a rejoin cancels.
- **Guardrail events**: every caller turn is scanned for volunteered Aadhaar/PAN/card/OTP numbers and prompt-injection phrasing, and every agent turn for approval promises ("guaranteed", "pre-approved"). Hits become `guardrail` trace events that carry the *kind* only, never the value. A **speech filter** (`SpeechFilter`, applied in the agent's `llm_node`) also checks each complete sentence of a reply before TTS. It replaces approval promises and repeated Aadhaar/PAN/card numbers with a safe line and records `reply_blocked` with the reasons. Because it filters the LLM output, the speech, transcript and conversation history all match. The LLM may draft a reply before the caller has finished, so a `reply_blocked` event can refer to a draft that was never spoken.
- The worker learns the caller's first name, email and the current IST time **only** from `GET /internal/v1/sessions/{id}/context` (the job metadata carries just the session id). The prompt is rendered with the name and date so the model can resolve "tomorrow at 4".

### Frontend (`frontend/`)
Routes: `/` landing · `/login` · `/signup` · `/call` (protected) · `/admin` → `/admin/leads`, `/admin/leads/:id`, `/admin/sessions`, `/admin/sessions/:id`, `/admin/users` (admin-only). The call screen shows the agent visualiser and state, mute, end call and a timer. Voice only (D9).

## Key flows

### Start a call
```mermaid
sequenceDiagram
    participant U as Browser
    participant A as Backend
    participant L as LiveKit
    participant W as Agent worker
    participant O as Sarvam
    U->>A: POST /api/v1/call-sessions (cookie)
    A->>A: check quota + no active session, create CallSession(created)
    A-->>U: 201 {session_id, livekit_url, token(ttl 15m, room call-<id>, agent dispatch {session_id})}
    U->>L: join room, publish mic
    L->>W: job(room, metadata session_id)
    W->>A: GET /internal/v1/sessions/{id}/context (first name, now IST, limits)
    W->>A: POST /internal/v1/sessions/{id}/status {active}
    W->>O: open streaming STT; LLM (instructions, tools) and TTS (speaker) on demand
    W-->>U: greeting audio (via LiveKit)
```

### Grounded answer with a tool
```
user audio → Sarvam STT (transcript + end of turn) → Sarvam LLM → function_call search_knowledge_base(query)
→ worker → POST /internal/v1/kb/search → embed query (OpenAI) → pgvector top-k → results
→ worker returns tool output → Sarvam LLM writes the answer → Sarvam TTS speaks it → transcripts + trace flushed
```

## Configuration (`.env`)

`SARVAM_API_KEY`, `SARVAM_LANGUAGE`, `SARVAM_STT_MODEL`, `SARVAM_LLM_MODEL`, `SARVAM_LLM_TEMPERATURE`, `SARVAM_TTS_MODEL`, `SARVAM_TTS_SPEAKER`, `SARVAM_TTS_PACE` · `OPENAI_API_KEY`, `OPENAI_EMBEDDING_MODEL`, `EVAL_AGENT_MODEL` (Sarvam), `EVAL_JUDGE_MODEL` (OpenAI) · `LIVEKIT_URL`, `LIVEKIT_PUBLIC_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` · `DATABASE_URL` · `JWT_SECRET`, `SESSION_TTL_HOURS=12` · `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` · `ADMIN_EMAILS` · `INTERNAL_API_TOKEN` · `CALL_MAX_MINUTES=10`, `CALLS_PER_DAY=10`, `KB_MIN_SCORE=0.35`, `RETENTION_DAYS=30` · `FRONTEND_ORIGIN`.

## Local deployment

| Service | Image / build | Host port |
|---|---|---|
| `db` | `pgvector/pgvector:pg16` (named volume) | 5432 (dev only) |
| `livekit` | `livekit/livekit-server --dev --bind 0.0.0.0` | 7880 (WS), 7881/tcp, 7882/udp |
| `backend` | `backend/Dockerfile`. Entrypoint runs `alembic upgrade head` and seeds (idempotent), then starts uvicorn | 8000 |
| `agent` | `agent/Dockerfile`. `python -m nivara_agent start` | none |
| `evals` (profile `eval`) | same image, runs `ai/evaluators/run_evals.py`; reports to `ai/evaluators/reports/` | none |
| `frontend` | `frontend/Dockerfile` (Vite dev server; nginx build for prod later) | 5173 |

Google OAuth redirect URI for local use: `http://localhost:5173/api/v1/auth/google/callback`. It goes through the SPA origin (Vite proxies `/api` to the backend), so the session cookie lands on the same origin as the app. Create the OAuth client in Google Cloud Console (README, "Google sign-in").

## Online deployment (free tiers)

SPA on Netlify (proxying `/api/*` to the backend, so the cookie stays same-origin), backend on Render, Postgres + pgvector on Supabase (session pooler), and LiveKit Cloud for both the media server and the agent worker. Step-by-step guide: [DEPLOYMENT.md](../DEPLOYMENT.md).

## Migration from OpenAI Realtime

This repo started as the OpenAI Realtime version. What changed:

| Area | Before (OpenAI Realtime) | Now (Sarvam) |
|---|---|---|
| Call model | One speech-to-speech model | Three services: STT → LLM → TTS (`build_session` in `agent/src/nivara_agent/worker.py`) |
| Turn detection | Realtime server VAD | Sarvam STT's own VAD (`turn_handling={"turn_detection": "stt"}`) |
| Voice | `marin`, not Indian-accented | `bulbul:v3` speaker `priya`, Indian English |
| Agent settings | `OPENAI_REALTIME_MODEL`, `OPENAI_REALTIME_VOICE` | `SARVAM_*` (see Configuration) |
| Usage per call | audio and text tokens | `llm_input_tokens`, `llm_output_tokens`, `stt_audio_seconds`, `tts_characters`, `tts_audio_seconds`, `duration_seconds` (backend `Usage` schema, admin call page) |
| Prompt | `s4.0` | `s5.0-sarvam`: adds a rule to write only speakable words |
| Evals | OpenAI text model as the agent | Sarvam LLM as the agent; OpenAI judge |
| Unchanged | | Frontend call page, LiveKit tokens and dispatch, the seven tools and all backend rules, OpenAI embeddings for the knowledge base, hosting |

## Risks

| Risk | Mitigation |
|---|---|
| The LLM says a figure without calling a tool | Prompt rule plus eval check (NFR-2), with the evals now run against the Sarvam LLM. Tool results carry figures as text the model can quote. Low temperature |
| Slower replies than speech-to-speech | Three hops per turn (STT → LLM → TTS). Streaming STT and TTS, short replies by prompt. Tune `SARVAM_TTS_PACE`, the LLM model and endpointing after a listening test |
| TTS reads symbols or digits badly | Prompt rule: numbers, dates and times in words, no symbols (prompt `s5.0-sarvam`) |
| Sarvam cost overrun | Per-user quotas, 10-minute cap, usage stored per session (LLM tokens, STT audio seconds, TTS characters) |
| WebRTC in Docker (UDP) | LiveKit dev mode with a single UDP port 7882 and TCP fallback 7881. Documented in README |
| 2-day deadline | Slice order in [roadmap.md](roadmap.md), with explicit cut-lines |
