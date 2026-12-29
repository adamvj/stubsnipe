# StubSnipe

Ticket price alerts for concerts and games. Paste an event link, set the most you want to pay, and get one email when the cheapest ticket reaches it. Each watch costs $5, once.

**Site:** <https://stubsnipe-579935012670.us-central1.run.app/>
Currently in preview: sample events and simulated prices. Nothing is charged and no email is sent.

## How it works

1. The customer submits an event link, a target price and an email address.
2. Stripe Checkout takes the payment, and Stripe's signed webhook activates the watch.
3. The app checks every active watch once a minute and records each price.
4. When the lowest price is at or below the target, it sends one email and the watch ends.

A watch is only sold if the ticket site is reporting a live price for that event.

| Ticket site | Live prices | Can be sold |
| --- | --- | --- |
| SeatGeek | Yes, if your API key has price access | Yes |
| Ticketmaster | No, its Discovery API only has event details | No |

## Run it locally

Needs Python 3.12 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
```

Open <http://localhost:8080>. The default `.env` uses demo mode, which needs no API keys: events are samples, checkout is simulated and alerts go to the log. **Simulate Price Drop** on a watch page runs the real check and alert code.

Run the tests with `python -m pytest`.

## Configuration

Set these in `.env` locally, or as environment variables in production. [.env.example](.env.example) lists them all.

| Variable | Needed in production | Purpose |
| --- | --- | --- |
| `DEMO_MODE` | `false` | Turns off sample events and simulated checkout |
| `APP_BASE_URL` | Yes | Public address, used in Stripe redirects and emails |
| `DATABASE_URL` | Yes | Postgres connection string |
| `SEATGEEK_CLIENT_ID` | Yes | Event and price lookups |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Yes | Payments |
| `RESEND_API_KEY`, `RESEND_FROM` | Yes | Alert emails, from a domain you've verified |
| `ADMIN_TOKEN` | Yes | Protects `POST /api/admin/poll-now` |
| `POLL_INTERVAL_SECONDS` | No, default 60 | Time between price checks |
| `WATCH_PRICE_CENTS` | No, default 500 | Price of a watch |

The app won't start with a live Stripe key if demo mode is on, or if the webhook secret or Resend key is missing.

## Deploy to production

StubSnipe runs on Google Cloud Run with a Postgres database such as Cloud SQL.

1. **Create the database.** Don't use SQLite here. Cloud Run's disk is in memory, so a restart would erase watches people have paid for.
2. **Store the secrets** in Secret Manager under the names below, and give the service's account the Secret Manager Secret Accessor role. For Cloud SQL, the database URL looks like `postgresql+psycopg://USER:PASSWORD@/DB?host=/cloudsql/PROJECT:REGION:INSTANCE`, and the account also needs the Cloud SQL Client role.
3. **Deploy:**

   ```bash
   gcloud run deploy stubsnipe \
     --source . \
     --region us-central1 \
     --allow-unauthenticated \
     --min-instances 1 --max-instances 1 --no-cpu-throttling \
     --add-cloudsql-instances PROJECT:REGION:INSTANCE \
     --set-env-vars "DEMO_MODE=false,APP_BASE_URL=https://YOUR_DOMAIN,RESEND_FROM=StubSnipe <alerts@YOUR_DOMAIN>" \
     --set-secrets "DATABASE_URL=database-url:latest,SEATGEEK_CLIENT_ID=seatgeek-client-id:latest,STRIPE_SECRET_KEY=stripe-secret-key:latest,STRIPE_WEBHOOK_SECRET=stripe-webhook-secret:latest,RESEND_API_KEY=resend-api-key:latest,ADMIN_TOKEN=admin-token:latest"
   ```

   One instance stays on with CPU always allocated, because price checks run inside the web process. This is billed around the clock.

4. **Add the Stripe webhook** at `https://YOUR_DOMAIN/webhook/stripe` for `checkout.session.completed` and `checkout.session.async_payment_succeeded`.
5. **Test it with Stripe test keys first.** Buy a watch with a target above the current price. It should trigger on the first check and send the email.

## API

| Route | What it does |
| --- | --- |
| `POST /api/watches` | Create a watch, returns `{watch_id, checkout_url}` |
| `GET /api/watches/{id}` | Status and recent prices |
| `POST /api/watches/{id}/checkout` | Return to an unfinished checkout |
| `POST /webhook/stripe` | Activate a watch after payment |
| `POST /api/admin/poll-now` | Check every active watch now. Send `ADMIN_TOKEN` as `X-Admin-Token` |
| `GET /health` | Health check |

Demo mode adds `GET /demo/checkout/{id}` and `POST /api/demo/drop-price/{id}`. Both return 404 in production.

[ARCHITECTURE.md](ARCHITECTURE.md) covers the design, the failure handling and the known limits.
