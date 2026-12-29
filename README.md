# StubSnipe

Set your price for a concert or game, pay $5 once, and get one email when the cheapest ticket reaches it.

**[Try the live demo](https://stubsnipe-579935012670.us-central1.run.app/)**: activate a watch, then select **Simulate Price Drop**. Nothing is charged and no email is sent.

- **One alert per watch.** Triggering is a single conditional database update, so polls that overlap can't both send.
- **Unknown prices stay unknown.** A missing price is stored as `NULL`, never `0`, and can't set off an alert.
- **Failures stay contained.** One broken event lookup doesn't affect other watches, and a failed email is retried.
- **Runs with no API keys.** Demo mode has sample events, simulated checkout and a button that triggers the full alert flow.
- **Swappable ticket sources.** SeatGeek, Ticketmaster and the demo source share one small interface.

## Quickstart

Needs Python 3.12 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
```

The `python -m` prefix makes sure the project's own packages are used, even if you have another `uvicorn` or `pytest` installed.

Open <http://localhost:8080>, enter an email, and select **Activate Watch ($5)**. On the next page, select **Simulate Price Drop**. That runs the same check, trigger and alert code as a real price drop. In demo mode the email goes to the server log and is previewed on the page.

Run the tests:

```bash
python -m pytest
```

## How it works

1. `POST /api/watches` looks up the event and saves a watch as `pending_payment`.
2. Stripe Checkout takes the payment. Its signed webhook moves the watch to `active`.
3. A scheduler checks every active watch once a minute and records each price.
4. At or below the target, the watch moves to `triggered` and Resend sends one email.

[ARCHITECTURE.md](ARCHITECTURE.md) has the diagram, the failure cases and the tradeoffs.

**Stack:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy Core on SQLite, Jinja2, Tailwind, Stripe Checkout, Resend, APScheduler, pytest.

| Route | What it does |
| --- | --- |
| `GET /` | Landing page and watch form |
| `GET /watch/{id}` | Live status page |
| `POST /api/watches` | Create a watch, returns `{watch_id, checkout_url}` |
| `GET /api/watches/{id}` | Status and recent price snapshots |
| `POST /api/watches/{id}/checkout` | Return to an abandoned checkout |
| `POST /webhook/stripe` | Activate a watch after payment |
| `POST /api/admin/poll-now` | Run one polling cycle. Needs `X-Admin-Token` outside demo mode |
| `POST /api/demo/drop-price/{id}` | Simulate a drop (demo only) |
| `GET /demo/checkout/{id}` | Simulated payment (demo only) |
| `GET /health` | Health check |

## Deploy the demo to Cloud Run

```bash
gcloud run deploy stubsnipe \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --max-instances 1 \
  --set-env-vars DEMO_MODE=true
```

Then set the public address it printed, so links in the alert point to the right place:

```bash
gcloud run services update stubsnipe --region us-central1 \
  --update-env-vars APP_BASE_URL=https://<your-service-url>
```

This scales to zero when nobody is visiting. Two things follow, and both are fine for a demo:

- **Watches are temporary.** Cloud Run's disk is in memory, so SQLite resets whenever the instance stops.
- **Background polling pauses between requests.** The **Simulate Price Drop** button still works because it polls inside its own request.

## Before you take real payments

A paid watch has to survive a restart and keep polling, so the demo setup isn't enough.

1. **Use a persistent database.** Point `DATABASE_URL` at Postgres, such as Cloud SQL. On Cloud Run's own disk, a restart would erase watches people paid for.
2. **Keep polling running.** Redeploy with `--min-instances 1 --no-cpu-throttling`. This bills for an always-on instance.
3. **Set the live configuration:** `DEMO_MODE=false`, `APP_BASE_URL`, `ADMIN_TOKEN`, `SEATGEEK_CLIENT_ID`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `RESEND_API_KEY`, and `RESEND_FROM` on a verified domain. Keep the secrets in Secret Manager (`--set-secrets`).
4. **Add the Stripe webhook.** Send `checkout.session.completed` and `checkout.session.async_payment_succeeded` to `https://<your-domain>/webhook/stripe`.
5. **Check that SeatGeek returns prices for your key.** `stats.lowest_price` can be null. StubSnipe won't charge for an event without a price, so a key without price access means no sales.

The app refuses to start with a live Stripe key if demo mode is on, or if the webhook secret or Resend key is missing.

**Ticketmaster watches can't be sold.** Its Discovery API has event details but no live ticket prices.

## Recruiter Notes

**Why provider adapters?** Ticket sites differ in URLs, authentication and what "price" means. Each adapter answers two questions: is this link yours, and what is the lowest price now? The watcher never learns which site it's talking to. That's also why the demo and the tests run the production code path with no keys.

**Why so careful about null prices?** If a missing price became `0`, every watch on that event would fire at once. Prices are cleaned at the adapter boundary, stored as `NULL`, and compared in SQL, where `NULL <= target` is never true. The same rule protects payment: with no price to compare, the app won't take the $5.

**Why conditional state changes?** The scheduler, a manual poll and a replayed Stripe webhook can all act on one watch at the same moment. Each change is one `UPDATE ... WHERE status = <expected>`, so the database picks a single winner. Sending is tracked separately in `notified_at`: a failed email is retried with a Resend idempotency key, so the customer gets the alert they paid for without duplicates.
