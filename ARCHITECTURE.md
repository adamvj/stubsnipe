# Architecture

StubSnipe is one FastAPI process. It serves the pages, the API and the Stripe webhook, and runs the polling job on a background thread.

## Flow

```mermaid
sequenceDiagram
    actor User
    participant API as FastAPI
    participant DB as SQLite
    participant Stripe
    participant Job as Scheduler
    participant Provider as Ticket provider
    participant Resend

    User->>API: POST /api/watches
    API->>Provider: fetch(event)
    Provider-->>API: name, venue, lowest price
    API->>DB: insert watch (pending_payment)
    API->>Stripe: create Checkout session
    API-->>User: checkout_url
    User->>Stripe: pay $5
    Stripe->>API: signed webhook
    API->>DB: pending_payment to active

    loop every 60 seconds
        Job->>DB: load active watches
        Job->>Provider: fetch(event), once per event
        Provider-->>Job: lowest price, or unknown
        Job->>DB: record snapshot
        opt price at or below target
            Job->>DB: active to triggered
            Job->>Resend: send alert (idempotency key)
            Resend-->>User: price-drop email
            Job->>DB: set notified_at
        end
    end
```

In demo mode the mock provider replaces the ticket site, `/demo/checkout/{id}` replaces Stripe, and the log replaces Resend. Everything else is the same code.

## Modules

| Module | Responsibility |
| --- | --- |
| `main.py` | Wiring, scheduler lifespan, routes |
| `watcher.py` | Poll, compare, trigger, deliver |
| `db.py` | Schema and every query, including the state transitions |
| `payments.py` | Checkout sessions and webhook verification |
| `notifier.py` | Alert content and sending |
| `providers/` | One adapter per ticket source |

## Provider adapters

```python
class EventProvider(ABC):
    def parse_url(self, url: str) -> str | None: ...
    def fetch(self, external_id: str) -> PriceSnapshot: ...
```

`PriceSnapshot` holds the event name, the venue and `lowest_price: float | None`. To add a source, write one class and register it in `providers/__init__.py`.

- **User URLs are parsed, never fetched.** An adapter checks the hostname and extracts an id. Requests go only to hard-coded API hosts, so a pasted link can't be used to reach internal addresses.
- **Errors carry no URLs.** API keys travel in query strings, so adapters raise short messages without them. `httpx` request logging is turned down, and the log formatter redacts known keys as a second layer.
- **SeatGeek** supplies `stats.lowest_price`. Null means unknown.
- **Ticketmaster's Discovery API is a catalog.** It has event metadata but no seat-level or resale listings. Its optional `priceRanges` field is a face-value range, not the cheapest ticket on sale, so the adapter ignores it and always reports an unknown price.

## Watch states

```mermaid
stateDiagram-v2
    [*] --> pending_payment
    pending_payment --> active: payment confirmed
    active --> triggered: price at or below target
    triggered --> [*]
```

Each transition is a single `UPDATE ... WHERE status = <expected>`. If callers race, one matches the row and the rest change nothing. `cancelled` is reserved in the schema for refunds and has no route yet.

## Failure cases

| What happens | Result |
| --- | --- |
| Provider returns no price | `missing_price` snapshot. No trigger, last known price kept |
| Provider times out or errors | `error` snapshot. Other watches carry on |
| Two polls overlap | One wins the transition, one email |
| Email fails | Watch stays `triggered` with `notified_at` empty. Retried each cycle for 23 hours |
| Crash after sending, before recording it | The retry reuses its idempotency key, so Resend drops the repeat |
| Stripe replays a webhook | The second one changes nothing |
| Checkout is abandoned and reopened | The open session is reused, so nobody pays twice |
| No price when a paid watch is created | Refused before checkout |

The retry window sits just inside the 24 hours that Resend remembers idempotency keys.

## Additions to the original spec

- **`notified_at` column.** With only `triggered`, an email that failed after the state change would be lost, and the customer had paid for it.
- **Admin token on `poll-now` outside demo mode.** Otherwise anyone could run up provider API usage.
- **Two routes:** `/demo/checkout/{id}`, the simulated payment step, and `/api/watches/{id}/checkout`, to resume an abandoned payment.

## Tradeoffs

**SQLite or Postgres.** SQLite needs no setup and suits a single instance. Cloud Run's disk is in memory, so it is wiped whenever an instance stops. Real payments need Postgres, set through `DATABASE_URL`. Queries use SQLAlchemy Core, so no code changes.

**APScheduler or Celery or Cloud Scheduler.** An in-process job adds no infrastructure and is easy to follow. It also ties polling to the web process: on Cloud Run it needs one always-on instance with CPU always allocated. The next step up is Cloud Scheduler calling `POST /api/admin/poll-now`, which allows scaling to zero. Celery would make sense once one process can't get through all the events in a cycle.

**Email or SMS.** A text is faster to notice. In the US, app-to-person texting from ordinary numbers requires A2P 10DLC brand and campaign registration, plus opt-out handling. Email needs one verified domain.

**Server-rendered pages with Tailwind's browser build.** No Node toolchain and one container. The cost is styling compiled in the browser on each load. A build step producing a static stylesheet would be the first front-end improvement.

**Known limits.** There is no rate limiting on watch creation, no accounts (the watch link's random id is the only access control), no refunds, and no expiry when an event has passed.
