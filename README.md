# StubSnipe

Flight alerts that follow your rules. Say what you'd actually book (nonstop only, carry-on included, leaving between certain hours, under a set price) and get one email when a flight fits. Each watch costs $5, once.

**Site:** <https://stubsnipe-579935012670.us-central1.run.app/>
Currently in preview, with simulated flights. Nothing is charged and no email is sent.

## Why strict rules

Free fare alerts track the cheapest ticket on a route. That ticket is often one you wouldn't take: a 5:30 AM departure, a connection, or a fare with no carry-on. StubSnipe removes every flight that breaks a rule before it looks at prices, so an alert always means a flight you said yes to in advance.

## How it works

1. The customer enters a route, dates, rules, a top price and an email address.
2. Stripe Checkout takes the payment, and Stripe's signed webhook activates the watch.
3. The app searches on a schedule, drops flights that break a rule, and records the cheapest one left.
4. When that price is within the limit, it sends one email naming the flight, and the watch ends.

Prices are totals for one adult in economy. Nonstop and carry-on rules apply to both directions of a round trip. The departure window applies to the outbound flight. A watch also ends once its departure date has passed.

## Run it locally

Needs Python 3.12 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
```

Open <http://localhost:8080>. The default `.env` uses demo mode, which needs no API keys: three routes with simulated flights, simulated checkout, and alerts written to the log. **Simulate Price Drop** on a watch page runs the real matching and alert code.

Run the tests with `python -m pytest`.

## Flight data

| Source | Status |
| --- | --- |
| Simulated flights | Built in, used in demo mode |
| [Duffel](https://duffel.com) | Adapter included. Used when `DEMO_MODE=false` and `DUFFEL_ACCESS_TOKEN` is set |
| Amadeus Self-Service | Not available. Amadeus closed it on July 17, 2026 |

**Settle these with Duffel before using a live token:**

- **Permission.** Its services agreement rules out metasearch use and is written for apps that book flights through it. Alerts without booking may not be allowed, so get a written answer.
- **Cost.** Searches beyond 1,500 per booking cost $0.005 each. Checking one route every 15 minutes is 96 searches a day, or about $0.48. A $5 watch would cover roughly 10 days. Watches on the same route and dates share one search, and `POLL_INTERVAL_SECONDS` sets how often it runs.
- **Volume.** Duffel can suspend accounts that stay over that search ratio.

Another source needs one class with a `search` method. See [ARCHITECTURE.md](ARCHITECTURE.md).

## Configuration

Set these in `.env` locally, or as environment variables in production. [.env.example](.env.example) lists them all.

| Variable | Needed in production | Purpose |
| --- | --- | --- |
| `DEMO_MODE` | `false` | Turns off simulated flights and checkout |
| `APP_NAME` | No, default `StubSnipe` | Name shown on every page and email |
| `APP_BASE_URL` | Yes | Public address, used in Stripe redirects and emails |
| `DATABASE_URL` | Yes | Postgres connection string |
| `DUFFEL_ACCESS_TOKEN` | Yes | Flight searches |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Yes | Payments |
| `RESEND_API_KEY`, `RESEND_FROM` | Yes | Alert emails, from a domain you've verified |
| `ADMIN_TOKEN` | Yes | Protects `POST /api/admin/poll-now` |
| `POLL_INTERVAL_SECONDS` | No | Time between checks. Default 900, or 60 in demo mode |
| `WATCH_PRICE_CENTS` | No, default 500 | Price of a watch |

The app won't start with a live Stripe key if demo mode is on, if the webhook secret or Resend key is missing, or if the Duffel token is missing or a test token.

## Deploy the preview

```bash
gcloud run deploy stubsnipe \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --max-instances 1 \
  --set-env-vars "DEMO_MODE=true,APP_BASE_URL=https://stubsnipe-579935012670.us-central1.run.app"
```

It scales to zero when idle, which resets its watches.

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
     --set-secrets "DATABASE_URL=database-url:latest,DUFFEL_ACCESS_TOKEN=duffel-access-token:latest,STRIPE_SECRET_KEY=stripe-secret-key:latest,STRIPE_WEBHOOK_SECRET=stripe-webhook-secret:latest,RESEND_API_KEY=resend-api-key:latest,ADMIN_TOKEN=admin-token:latest"
   ```

   One instance stays on with CPU always allocated, because price checks run inside the web process. This is billed around the clock.

4. **Add the Stripe webhook** at `https://YOUR_DOMAIN/webhook/stripe` for `checkout.session.completed` and `checkout.session.async_payment_succeeded`.
5. **Test it with Stripe and Duffel test keys first.** Buy a watch with a high limit and no rules. It should trigger on the first check and send the email.

## API

| Route | What it does |
| --- | --- |
| `POST /api/watches` | Create a watch, returns `{watch_id, checkout_url}` |
| `GET /api/watches/{id}` | Status, matched flight and recent prices |
| `POST /api/watches/{id}/checkout` | Return to an unfinished checkout |
| `POST /webhook/stripe` | Activate a watch after payment |
| `POST /api/admin/poll-now` | Check every active watch now. Send `ADMIN_TOKEN` as `X-Admin-Token` |
| `GET /health` | Health check |

Demo mode adds `GET /demo/checkout/{id}` and `POST /api/demo/drop-price/{id}`. Both return 404 in production.
