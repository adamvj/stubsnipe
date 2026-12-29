# CLAUDE.md — StubSnipe

## 1. Project Overview
**StubSnipe** is a lightweight, dark-mode ticket price-drop monitor built for concerts, festivals, and sports events. Users paste an event URL (or pick a live/demo event), set an all-in target price, pay **$5 one-time** via Stripe Checkout to activate a watch, and get an instant email alert (via Resend) the moment the lowest listing hits `<= target_price`.

### Goals
- Ship a complete, working full-stack web app deployable to **Google Cloud Run** today.
- Keep the architecture dead simple, deterministic, and thoroughly documented for engineering recruiters reviewing the GitHub repo.
- Run cleanly out of the box with zero API keys in `DEMO_MODE=true` using a realistic mock provider and simulated Stripe checkout, while supporting real SeatGeek, Ticketmaster, Stripe, and Resend credentials via `.env`.

---

## 2. Tech Stack
- **Backend:** Python 3.12+, **FastAPI**, **Pydantic v2**, **SQLAlchemy** (or `sqlite3` / async `aiosqlite` — keep it minimal with **SQLite** by default, swappable via `DATABASE_URL`).
- **Frontend:** Server-rendered **Jinja2 templates** + **Tailwind CSS (CDN)** + tiny vanilla JS (no heavy Node build step so the repo stays fast and single-container). Dark, sharp, consumer-grade aesthetic (deep charcoal `#0B0B0F`, crisp white typography, electric emerald `#10B981` accents).
- **Payments:** **Stripe Checkout** (`stripe` SDK) + `POST /webhook/stripe` signature verification.
- **Notifications:** **Resend** Python SDK (`resend.Emails.send`) for instant HTML price-drop alerts (log to console when `DEMO_MODE=true` or `RESEND_API_KEY` is unset).
- **Background Polling:** Lightweight `APScheduler` interval job running inside FastAPI lifespan (plus a manual `POST /api/admin/poll-now` endpoint for instant testing and demos).
- **Testing:** `pytest` + `httpx` (`TestClient`).
- **Containerization:** `Dockerfile` optimized for **Google Cloud Run** (listens on `$PORT`, default `8080`).

---

## 3. Directory Structure
Create this exact layout:
```text
stubsnipe/
├── app/
│   ├── __init__.py
│   ├── main.py              # FastAPI app, lifespan scheduler, HTML routes, API & Stripe webhook
│   ├── config.py            # Pydantic BaseSettings loading from .env
│   ├── db.py                # SQLite schema initialization & CRUD helpers
│   ├── models.py            # Pydantic request/response & domain schemas
│   ├── watcher.py           # Core polling, threshold check, deduplication & alert dispatch
│   ├── notifier.py          # Resend email sender + console fallback
│   ├── payments.py          # Stripe Checkout session creation + webhook handler
│   ├── providers/
│   │   ├── __init__.py      # Provider factory / registry
│   │   ├── base.py          # Abstract EventProvider interface & PriceSnapshot dataclass
│   │   ├── mock.py          # Realistic fluctuating demo events (works with zero API keys)
│   │   ├── seatgeek.py      # SeatGeek Platform API adapter (client_id auth)
│   │   └── ticketmaster.py  # Ticketmaster Discovery API metadata adapter (apikey auth)
│   └── templates/
│       ├── index.html       # Hero landing page + live watch form + active demo tracker
│       └── status.html      # Watch confirmation / live price history page
├── tests/
│   ├── __init__.py
│   ├── test_watcher.py      # Unit tests: price trigger, null-price safety, deduping, error isolation
│   └── test_api.py          # Integration tests: create watch, demo checkout, poll-now, webhook
├── .env.example
├── .gitignore
├── Dockerfile
├── requirements.txt
├── ARCHITECTURE.md          # System diagram (Mermaid), tradeoffs, provider adapter design
├── README.md                # Crisp recruiter-friendly README with quickstart, stack & live flow
└── CLAUDE.md

```

---

## 4. Database Schema (SQLite)

Table: `watches`

* `id` (TEXT PRIMARY KEY — UUID)
* `event_provider` (TEXT — `"mock" | "seatgeek" | "ticketmaster"`)
* `event_external_id` (TEXT)
* `event_name` (TEXT)
* `event_url` (TEXT)
* `venue` (TEXT, nullable)
* `target_price` (REAL — must be > 0)
* `contact_email` (TEXT)
* `status` (TEXT — `"pending_payment" | "active" | "triggered" | "cancelled"`)
* `last_seen_price` (REAL, nullable — **never** coerce missing/null prices to `0`)
* `last_checked_at` (TEXT, nullable — ISO-8601 UTC)
* `triggered_at` (TEXT, nullable — ISO-8601 UTC)
* `stripe_session_id` (TEXT, nullable)
* `created_at` (TEXT — ISO-8601 UTC)

Table: `price_snapshots`

* `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
* `watch_id` (TEXT, foreign key to `watches.id`)
* `observed_price` (REAL, nullable)
* `observed_at` (TEXT — ISO-8601 UTC)
* `status` (TEXT — `"ok" | "error" | "missing_price"`)

---

## 5. Core Business Rules & Edge Cases

1. **Null-price safety:** If a provider returns `None` for price (or times out), record `status="missing_price"` or `"error"` in `price_snapshots` and **never** trigger an alert.
2. **Idempotent / deduplicated alerts:** Once a watch triggers (`last_seen_price <= target_price` while `status == "active"`), atomically transition it to `status = "triggered"` and record `triggered_at` so the user is never spammed twice.
3. **Provider fallback / error isolation:** One failing event fetch must never crash the polling loop for other watches. Log errors cleanly and continue.
4. **Demo Mode (`DEMO_MODE=true`):**
* Pre-seeds 3 realistic sample events (e.g., *Don Toliver — Austin*, *Travis Scott — Dallas*, *FC Barcelona vs. Real Madrid*).
* Clicking **"Activate Watch ($5)"** simulates Stripe checkout immediately (redirects to `/watch/{id}?activated=1`) when `STRIPE_SECRET_KEY` is not set.
* Includes a **"Simulate Price Drop"** button on the `/watch/{id}` page (only visible when `DEMO_MODE=true`) so anyone reviewing the live app can watch the full poll -> trigger -> alert flow in 2 seconds.


5. **Security:** Never commit secrets, validate URLs/emails with Pydantic, redact API keys from logs, and verify Stripe webhook signatures with `stripe.Webhook.construct_event`.

---

## 6. API Endpoints

* `GET /` — Landing page + create-watch form + featured demo events.
* `GET /watch/{watch_id}` — Live watch status page with target price, current lowest price, price snapshot history, and status badge (`pending_payment`, `active`, `triggered`).
* `POST /api/watches` — Create a new watch (`status="pending_payment"`). Returns `{ watch_id, checkout_url }`.
* `GET /api/watches/{watch_id}` — JSON status + recent `price_snapshots`.
* `POST /webhook/stripe` — Handle `checkout.session.completed` to transition `pending_payment` -> `active`.
* `POST /api/admin/poll-now` — Manually run one polling cycle across all active watches (returns summary counts: `checked`, `triggered`, `errors`).
* `POST /api/demo/drop-price/{watch_id}` — (Only enabled when `DEMO_MODE=true`) Force next mock price below `target_price` and trigger a poll immediately.
* `GET /health` — Health check returning `{ "status": "ok", "demo_mode": bool }`.

---

## 7. Provider Implementation Notes

* **SeatGeek (`app/providers/seatgeek.py`):**
* Base URL: `https://api.seatgeek.com/2/events/{event_id}` with query param `client_id`.
* Extract `stats.lowest_price` (treat `None` as unknown).
* Never log the full query string containing `client_id`.


* **Ticketmaster (`app/providers/ticketmaster.py`):**
* Base URL: `https://app.ticketmaster.com/discovery/v2/events/{event_id}.json` with query param `apikey`.
* Note clearly in code comments and `ARCHITECTURE.md` that Ticketmaster's Discovery API is primarily a catalog/metadata endpoint without seat-level resale listings.


* **Mock (`app/providers/mock.py`):**
* Returns realistic event names, venues, and slightly fluctuating prices around a seeded baseline so the entire app and tests work reliably with zero external keys.



---

## 8. Documentation & Code Quality Requirements

* **README.md** must include:
* One-line pitch + feature bullets.
* Clear local quickstart (`pip install`, `.env`, `uvicorn`, `pytest`).
* Cloud Run deployment command.
* Short "Recruiter Notes" section explaining why the provider adapter pattern, null-price safety, and idempotent state transitions were designed this way.


* **ARCHITECTURE.md** must include:
* A clean **Mermaid** sequence/architecture diagram showing User -> FastAPI -> Stripe -> Scheduler -> Provider -> Resend.
* Tradeoffs section (SQLite vs. Postgres, APScheduler vs. Celery/Cloud Scheduler, email alerts vs. SMS A2P 10DLC).


* **Tests:** Run `pytest` after building and fix any failures so 100% of tests pass before finishing.
