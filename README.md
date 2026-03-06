# Memory Engine — Agentic AI Communication Platform

> **Phase 1**: Context-aware AI agent across WhatsApp + Email channels  
> For apartment complexes with hundreds of flats per block, multiple blocks, multiple properties.

---

## Table of Contents

1. [Architecture Overview](#architecture-overview)
2. [Service Map](#service-map)
3. [Message Flow: WhatsApp](#message-flow-whatsapp)
4. [Message Flow: Email](#message-flow-email)
5. [AI Model Routing](#ai-model-routing)
6. [Language System](#language-system)
7. [Configuration System (JSON)](#configuration-system)
8. [Quick Start](#quick-start)
9. [Environment Variables](#environment-variables)
10. [Scalability Design](#scalability-design)
11. [API Reference](#api-reference)
12. [Adding a New Language](#adding-a-new-language)
13. [Adding a New Model](#adding-a-new-model)
14. [Testing](#testing)
15. [Project Structure](#project-structure)

---

## Architecture Overview

```
                     ┌──────────────┐    ┌──────────────┐
                     │  WhatsApp    │    │    Email     │
                     │  Business    │    │  IMAP/SMTP   │
                     │  API (Meta)  │    │              │
                     └──────┬───────┘    └──────┬───────┘
                            │                   │
                     ┌──────▼───────────────────▼───────┐
                     │         Nginx Gateway             │
                     │    (Rate limiting, routing)       │
                     └──────┬───────────────────┬───────┘
                            │                   │
              ┌─────────────▼─────┐   ┌─────────▼──────────┐
              │  WhatsApp Service  │   │   Email Service     │
              │  FastAPI :8001     │   │  FastAPI :8002      │
              │  • Webhook verify  │   │  • IMAP poll thread │
              │  • Sig validation  │   │  • HTML → text      │
              │  • Rate limiting   │   │  • Thread detection │
              │  • Mark as read    │   │  • Context extract  │
              └────────┬──────────┘   └──────────┬──────────┘
                       │                          │
                       └──────────┬───────────────┘
                                  │
                       ┌──────────▼──────────┐
                       │    AI Agent Service  │
                       │    FastAPI :8003     │
                       │                     │
                       │  1. Classify issue  │
                       │  2. Load DB context │
                       │  3. Route to handler│
                       │  4. MiniMax LLM     │
                       │  5. Vendor select   │
                       │  6. Build response  │
                       └──────────┬──────────┘
                                  │
              ┌───────────────────┼──────────────────────┐
              │                   │                      │
    ┌─────────▼───────┐  ┌────────▼────────┐  ┌────────▼────────┐
    │   PostgreSQL     │  │      Redis       │  │  Celery Workers  │
    │  (CRM data,      │  │  (Sessions,      │  │  (Async tasks:   │
    │   tickets,       │  │   cache, queues) │  │   WA send, email │
    │   vendors)       │  │                  │  │   notify, log)   │
    └──────────────────┘  └──────────────────┘  └──────────────────┘
              │
    ┌─────────▼──────────┐
    │  Django CRM :8080   │
    │  (Admin, REST API,  │
    │   property mgmt)    │
    └─────────────────────┘
```

---

## Service Map

| Service | Port | Technology | Role |
|---------|------|------------|------|
| `whatsapp_service` | 8001 | FastAPI + uvicorn | Meta webhook, outbound WA API |
| `email_service` | 8002 | FastAPI + IMAP thread | IMAP poll, SMTP send |
| `ai_agent` | 8003 | FastAPI + MiniMax | Orchestration, LLM reasoning |
| `crm_django` | 8080 | Django + DRF | Admin, REST API, DB management |
| `celery_whatsapp` | — | Celery worker | WA task queue |
| `celery_email` | — | Celery worker | Email task queue |
| `celery_ai` | — | Celery worker | AI logging queue |
| `celery_beat` | — | Celery beat | Scheduled tasks |
| `postgres` | 5432 | PostgreSQL 16 | Primary database |
| `redis` | 6379 | Redis 7 | Sessions, cache, queues |
| `nginx` | 80/443 | Nginx | Gateway, rate limiting |
| `flower` | 5555 | Flower | Celery monitoring |

---

## Message Flow: WhatsApp

```
Meta Server → POST /webhook/whatsapp (Nginx)
    → WhatsApp Service (FastAPI)
        1. Verify X-Hub-Signature-256
        2. Parse webhook payload (WhatsAppMessageParser)
        3. Normalize: text / audio / image / interactive
        4. Immediately return HTTP 200 to Meta (≤5s SLA)
        5. Background task: processor.process_message()
            a. Mark message as "read" (typing indicator UX)
            b. Detect language (langdetect + phone prefix hint)
            c. Load/update ConversationSession in Redis
            d. POST to AI Agent /process
            e. Receive AI reply
            f. Send reply via WhatsApp API (text or interactive buttons)
            g. Update Redis session with assistant turn
```

### Key WhatsApp Features
- **Signature verification**: `HMAC-SHA256` of request body
- **Rate limiting**: Token bucket — 80 msg/sec, configurable in `config/channels.json`
- **Interactive buttons**: Confirmation flows (vendor confirm/cancel)
- **Mark as read**: Immediate, before processing, for UX
- **Background processing**: FastAPI `BackgroundTasks` — webhook returns instantly

---

## Message Flow: Email

```
IMAP Server (Gmail/etc.)
    → IMAPPoller (background thread, polls every 30s)
        1. Connect SSL to IMAP server
        2. Search UNSEEN in INBOX + Support folders
        3. Fetch RFC822 raw bytes
        4. EmailParser.parse_raw():
            a. Decode headers (Subject, From, Message-ID, In-Reply-To)
            b. Extract plain text (prefer) or strip HTML
            c. Remove quoted reply text (> prefixed lines)
            d. Extract context: flat/block/issue type from body
            e. Extract attachments (filtered by type + size)
        5. asyncio.run_coroutine_threadsafe() → EmailProcessor
        6. Language detection
        7. Update Redis session (thread-aware via In-Reply-To)
        8. POST to AI Agent /process
        9. SMTP send reply (Re: original subject, In-Reply-To header)
        10. If escalation: notify property manager
```

### Key Email Features
- **Thread detection**: Tracks `In-Reply-To` / `References` headers for conversation continuity
- **Context extraction**: Regex extracts flat/block numbers, ticket IDs, issue keywords from body
- **HTML email replies**: Auto-generates professional HTML version of AI response
- **Thread-safe IMAP**: Single-worker `email_service` + `asyncio.run_coroutine_threadsafe`
- **Escalation routing**: CC property manager when `escalate: true` from AI agent

---

## AI Model Routing

Model selection is **fully config-driven** (`config/models.json`). No hardcoded model names in code.

```
Inbound message
    ↓
IssueClassifier.classify()
    ↓
get_model_for_issue(issue_type, message_length, turn_count)
    ↓
Routing rules:
    ┌─────────────────────────────┬──────────────────────────┐
    │ Complex (use M2.5)          │ Simple (use M2.5-speed)  │
    ├─────────────────────────────┼──────────────────────────┤
    │ vendor_selection            │ greeting                 │
    │ complaint / escalation      │ status_check             │
    │ owner_relay                 │ confirmation             │
    │ message > 150 chars         │ faq                      │
    │ turn_count ≥ 3              │ short messages           │
    └─────────────────────────────┴──────────────────────────┘
    ↓
Language override check (Spanish → M2.5 enforced)
    ↓
MiniMaxClient.chat(model_cfg)
```

### Models Available

| Model Key | MiniMax ID | Best For |
|-----------|------------|---------|
| `minimax-m2.5` | MiniMax-M2.5 | Complex vendor selection, multi-step reasoning |
| `minimax-m2.5-highspeed` | MiniMax-M2.5-highspeed | Real-time chat, quick replies |
| `minimax-m2.1` | MiniMax-M2.1 | Conversational flows, FAQ |
| `minimax-m2.1-highspeed` | MiniMax-M2.1-highspeed | Bulk/simple tasks |
| `minimax-m2` | MiniMax-M2 | Long documents, 200K context |
| `minimax-m2-her` | M2-her | Empathetic support, role-play |

---

## Language System

Languages are configured in `config/languages.json`. To add a new language:

1. Add an entry in `supported_languages`
2. Provide all `prompts` in the new language
3. Optionally set `model_override` for a language-specific model
4. Add phone prefix in `detection.whatsapp_country_hints`
5. **No code changes needed** — `get_prompt()` and `detect_language()` pick it up automatically.

### Current Languages

| Code | Name | WA Voice | Detection |
|------|------|----------|-----------|
| `en` | English | English_Elegant_Lady | Default |
| `es` | Spanish | Spanish_Graceful_Lady | langdetect + phone prefix |

---

## Configuration System

All runtime behavior is driven by **4 JSON files** in `/config/`. Services read these via `shared/config_loader.py` with `@lru_cache` for performance.

```
config/
├── models.json      ← AI model definitions, routing thresholds, API config
├── languages.json   ← Supported languages, prompts, TTS voices
├── channels.json    ← WhatsApp + Email settings, rate limits, parsing config
└── settings.json    ← Service ports, DB pool, Redis DBs, Celery queues
```

### Hot Reload
```python
from shared.config_loader import reload_configs
reload_configs()  # Clears LRU cache, next call reloads from disk
```

---

## Quick Start

### Prerequisites
- Docker & Docker Compose
- MiniMax API key (get at https://www.minimaxi.chat)
- Meta WhatsApp Business API access (phone number + access token)
- Gmail or SMTP server credentials

### 1. Clone & Configure
```bash
git clone <repo> memory-engine
cd memory-engine
cp .env.example .env
# Edit .env with your credentials
```

### 2. Start All Services
```bash
docker compose up -d
```

### 3. Run Database Migrations
```bash
docker compose exec crm_django python manage.py migrate
docker compose exec crm_django python manage.py createsuperuser
```

### 4. Load Test Data
```bash
docker compose exec postgres psql -U postgres memory_engine < /path/to/CRM_v2_test_data.sql
```

### 5. Expose WhatsApp Webhook (Dev)
```bash
# Use ngrok or similar to get a public HTTPS URL
ngrok http 80

# Set webhook URL in Meta Developer Console:
# https://<ngrok-url>/webhook/whatsapp
```

### 6. Test Email Flow
```bash
curl -X POST http://localhost:8002/process-test \
  -H "Content-Type: application/json" \
  -d '{
    "channel": "email",
    "sender_email": "tenant@example.com",
    "sender_name": "Test Tenant",
    "subject": "AC not working in bedroom",
    "body": "Hi, my air conditioning stopped working in the bedroom. Apartment 5B, Tower 3.",
    "message_id": "test-001",
    "thread_id": "test-001"
  }'
```

### Monitoring
- Celery tasks: http://localhost:5555 (Flower)
- Django admin: http://localhost:8080/admin
- Health check: http://localhost/health

---

## Scalability Design

Designed for **apartment-scale load**: 10 apartments × 5 blocks × 200 flats = 10,000 residents.

### Throughput Targets
| Channel | Peak Load | Design Capacity |
|---------|-----------|-----------------|
| WhatsApp | 500 msg/min | 4,800 msg/min (80/sec × workers) |
| Email | 200 emails/hour | 1,000 emails/hour |
| AI responses | 100 concurrent | Horizontal scale via workers |

### Scaling Strategies
```yaml
# Scale specific services independently:
docker compose up --scale whatsapp_service=3 ai_agent=4 celery_whatsapp=2
```

- **WhatsApp**: Stateless FastAPI — scale horizontally. Redis session store shared across instances.
- **Email**: Single instance (IMAP thread-safe). For multi-instance: use Redis job queue instead of direct IMAP.
- **AI Agent**: Stateless FastAPI — scale horizontally. DB connection pooling via SQLAlchemy (20 connections/instance).
- **Celery**: Per-queue workers. `celery_whatsapp` handles 16 concurrent WA sends; `celery_ai` handles AI logging.
- **Redis**: All session data and queues. Use Redis Cluster for >50K concurrent sessions.
- **PostgreSQL**: Connection pool (20 connections per service). Use PgBouncer for >500 concurrent.

---

## API Reference

### WhatsApp Service (port 8001)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/webhook` | Meta webhook verification |
| POST | `/webhook` | Receive inbound messages |
| POST | `/send/text` | Send text message |
| POST | `/send/template` | Send template message |
| POST | `/send/interactive` | Send button message |
| GET | `/session/{sender_id}` | Get conversation session |

### Email Service (port 8002)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| POST | `/send` | Send outbound email |
| POST | `/process-test` | Inject test email |
| GET | `/session/{sender_email}` | Get email session |

### AI Agent (port 8003)
| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| POST | `/process` | Process any message |
| POST | `/classify` | Classify message only (debug) |

### Django CRM (port 8080)
| Path | Description |
|------|-------------|
| `/admin/` | Django admin panel |
| `/api/tickets/` | Ticket CRUD |
| `/api/apartments/` | Apartment management |
| `/api/vendors/` | Vendor management |
| `/api/conversations/` | Conversation history |

---

## Adding a New Language

```json
// In config/languages.json → supported_languages:
"pt": {
  "code": "pt",
  "name": "Portuguese",
  "model_override": "minimax-m2.5",
  "tts_voice_id": "Portuguese_Lady",
  "speech_model": "speech-2.8-hd",
  "prompts": {
    "greeting": "Olá! Sou o assistente de propriedade. Como posso ajudar?",
    "ticket_created": "Seu ticket #{ticket_id} foi criado.",
    ...
  }
}
```

Then add phone prefix hint if needed:
```json
"detection.whatsapp_country_hints": {
  "+55": "pt"
}
```

**No code changes required.**

---

## Testing

```bash
# Unit tests
pytest tests/ -v

# Test specific service
pytest tests/test_whatsapp.py -v
pytest tests/test_email_parser.py -v
pytest tests/test_ai_agent.py -v

# Load test (requires locust)
locust -f tests/load_test.py --host http://localhost
```

---

## Project Structure

```
memory-engine/
├── config/                        ← JSON configs (single source of truth)
│   ├── models.json                ← MiniMax model definitions + routing
│   ├── languages.json             ← Multilingual prompts + TTS voices
│   ├── channels.json              ← WhatsApp + Email channel config
│   └── settings.json              ← Service ports, DB, Redis, Celery
│
├── shared/                        ← Shared modules (imported by all services)
│   ├── config_loader.py           ← JSON config reader with LRU cache
│   ├── minimax_client.py          ← Async MiniMax AI client + circuit breaker
│   ├── database.py                ← SQLAlchemy async + Redis session store
│   └── language_detector.py      ← Language detection utility
│
├── services/
│   ├── whatsapp_service/
│   │   └── main.py                ← WhatsApp FastAPI: webhook + sender + parser
│   ├── email_service/
│   │   └── main.py                ← Email FastAPI: IMAP poller + SMTP + parser
│   ├── ai_agent/
│   │   └── main.py                ← AI orchestration: classify + context + LLM
│   ├── crm/
│   │   ├── crm_project/
│   │   │   └── settings.py        ← Django settings
│   │   └── properties/
│   │       └── models.py          ← Django ORM models (apartments, tickets, etc.)
│   └── worker/
│       └── tasks.py               ← Celery tasks: notify, send, log, cleanup
│
├── docker/
│   ├── Dockerfile.fastapi         ← FastAPI service image
│   ├── Dockerfile.django          ← Django CRM image
│   ├── Dockerfile.worker          ← Celery worker image
│   └── nginx/nginx.conf           ← Gateway config
│
├── docker-compose.yml             ← Full stack orchestration
├── requirements.txt               ← Python dependencies
├── .env.example                   ← Environment template
└── README.md
```
