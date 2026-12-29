# Architecture

StubSnipe is one FastAPI process. It serves the pages, the API and the Stripe webhook, and runs the polling job on a background thread.

## Flow

```mermaid
sequenceDiagram
    actor User
    participant API as FastAPI
    participant DB as Database
    participant Stripe
    participant Job as Scheduler
    participant Flights as Flight provider
    participant Resend

    User->>API: POST /api/watches
    API->>Flights: search(route, dates)
    Flights-->>API: offers
    API->>DB: insert watch (pending_payment)
    API->>Stripe: create Checkout session
    API-->>User: checkout_url
    User->>Stripe: pay $5
    Stripe->>API: signed webhook
    API->>DB: pending_payment to active

    loop every 15 minutes
        Job->>DB: end watches whose flights have departed
        Job->>DB: load active watches
        Job->>Flights: search, once per route and dates
        Flights-->>Job: every offer
        Job->>Job: drop offers that break a rule, take the cheapest
        Job->>DB: record snapshot
        opt price within the limit
            Job->>DB: active to triggered
            Job->>Resend: send alert (idempotency key)
            Resend-->>User: email naming the flight
            Job->>DB: set notified_at
        end
    end
```

In demo mode the mock provider replaces the flight source, `/demo/checkout/{id}` replaces Stripe, the log replaces Resend, and checks run every minute. Everything else is the same code.

## Modules

| Module | Responsibility |
| --- | --- |
| `main.py` | Wiring, scheduler lifespan, routes |
| `watcher.py` | Search, match, trigger, deliver |
| `db.py` | Schema and every query, including the state transitions |
| `payments.py` | Checkout sessions and webhook verification |
| `notifier.py` | Alert content and sending |
| `templates/`, `static/` | Pages, styles, scripts and fonts |
| `providers/base.py` | The provider contract and the rule matching |
| `providers/mock.py`, `providers/duffel.py` | One adapter per flight source |

## Providers and rules

```python
class FlightProvider(ABC):
    def search(self, query: FlightQuery) -> list[Offer]: ...

def cheapest_match(offers: list[Offer], rules: FlightRules) -> PriceSnapshot: ...
```

A provider only searches. It returns every offer for a route and dates, each with its price, legs, stops, departure times and whether a carry-on is included. `cheapest_match` then applies the customer's rules and picks the cheapest offer left. Keeping these apart has three benefits:

- **Every source is filtered the same way.** An adapter can't apply a rule slightly differently.
- **Watches share searches.** Ten customers on one route and date cost one search per cycle, even with different rules.
- **The filter is a pure function,** so it is easy to test on its own.

`PriceSnapshot.raw_status` records why there is no price. `no_match` means flights exist but break the rules, which is the normal state of a watch. `no_offers` means nothing is on sale, and a watch can't be bought in that case.

To add a source, write one class and return it from `build_provider` in `providers/__init__.py`.

**Duffel notes.** Only USD offers are used. A carry-on counts only if every flight includes one. Offers have no public booking page, so the alert links to the watch page. The agreement and search costs need settling before live use, as README.md explains.

## Watch states

```mermaid
stateDiagram-v2
    [*] --> pending_payment
    pending_payment --> active: payment confirmed
    active --> triggered: a flight fits within the limit
    active --> expired: departure date passed
    triggered --> [*]
    expired --> [*]
```

Each transition is a single `UPDATE ... WHERE status = <expected>`. If callers race, one matches the row and the rest change nothing. `cancelled` is reserved in the schema for refunds and has no route yet.

## Failure cases

| What happens | Result |
| --- | --- |
| Cheap flight breaks a rule | Ignored before prices are compared |
| No flight fits | `missing_price` snapshot. No trigger, last match kept |
| Search times out or errors | `error` snapshot. Other watches carry on |
| Two polls overlap | One wins the transition, one email |
| A check finishes after the trigger | The flight named in the alert can't be overwritten |
| Email fails | Watch stays `triggered` with `notified_at` empty. Retried each cycle for 23 hours |
| Crash after sending, before recording it | The retry reuses its idempotency key, so Resend drops the repeat |
| Stripe replays a webhook | The second one changes nothing |
| Checkout is abandoned and reopened | The open session is reused, so nobody pays twice |
| No flights on sale when a watch is created | Refused before checkout |

The retry window sits just inside the 24 hours that Resend remembers idempotency keys.

## Tradeoffs

**SQLite or Postgres.** SQLite needs no setup and suits a single instance. Cloud Run's disk is in memory, so it is wiped whenever an instance stops. Real payments need Postgres, set through `DATABASE_URL`. Queries use SQLAlchemy Core, so no code changes.

**APScheduler or Celery or Cloud Scheduler.** An in-process job adds no infrastructure and is easy to follow. It also ties polling to the web process: on Cloud Run it needs one always-on instance with CPU always allocated. The next step up is Cloud Scheduler calling `POST /api/admin/poll-now`, which allows scaling to zero. Celery would make sense once one process can't get through all the routes in a cycle.

**Email or SMS.** A text is faster to notice. In the US, app-to-person texting from ordinary numbers requires A2P 10DLC brand and campaign registration, plus opt-out handling. Email needs one verified domain.

**Hand-written CSS or a framework.** Pages are Jinja templates with one stylesheet and two small scripts, all served from `app/static`. There is no build step, and no page loads code, styles or fonts from another site, which matters on a page that leads to payment. File URLs carry a content hash, so a deploy never shows a stale stylesheet.

**Rules in two languages.** The landing page applies a visitor's rules to example flights in the browser, so the window shades respond instantly. That repeats `FlightRules.allow` in `home.js`. It is display only: the server decides every real match.

## Known limits

- Watch creation has no rate limiting.
- There are no accounts. A watch link's random id is its only access control.
- Refunds are made in the Stripe dashboard and don't cancel the watch.
- A fare rule can only check what the provider reports. There is no separate "basic economy" filter, and some basic fares do include a carry-on.
- Searches are for one adult in economy.
- The tables have no migrations. A schema change needs one before it reaches a database with paid watches.
