# Latekey

Runs the guest list for events with a secret address. A host puts up a flyer, people RSVP, and confirmed guests are emailed the address two hours before doors. At the door, any phone's browser scans their passes. Hosts pay $19 per event. Guests pay nothing.

**Site:** <https://stubsnipe-579935012670.us-central1.run.app/>
This is a preview. Nothing is charged and no email is sent. The service and this repository still use an earlier name, StubSnipe.

## How a night works

1. **The host makes a flyer:** name, part of town, time, guest limit and the hidden address.
2. **They pay $19** and the event goes live. They can share its link, or a picture sized for stories and printing.
3. **Guests RSVP** and are emailed a private pass. The host can take everyone until it's full, or approve each person. After that there's a waitlist.
4. **The address goes out** by email, on time, to confirmed guests only.
5. **Plans change.** The host can message everyone. If the venue changes after the reveal, everyone who had the old address gets the new one.
6. **The door scans passes.** The host sends door staff a link that opens the scanner and nothing else. Green means let them in. Red means don't, and says why.
7. **Afterwards** the host sees who came, downloads the list, and can run the event again. Guests' names and emails are deleted after 30 days.

The host can add a payment note, such as a Venmo name. Latekey never handles that money.

## What it can't do

- **Stop someone handing over an unused pass.** Each pass works once, whoever holds it. That's why the door screen shows the guest's name in large type, so staff can ask for it.
- **Keep the address secret after the reveal.** Any confirmed guest can pass it on.
- **Catch everything while phones are offline.** Two phones without a signal could each let in the same pass. Latekey tells the host once they reconnect.
- **Refund a host.** Cancelling an event doesn't return the $19. Refunds are made in Stripe.

## Run it locally

Needs Python 3.12 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
```

Open <http://localhost:8080> and choose **Open the demo**. You get your own event with one guest inside, one on the list and one waiting. Payment is simulated and emails go to the log. Then:

1. Choose **Reveal Address Now (Demo)**.
2. Choose **Open the door** and tap **Maya Chen**. The screen goes green.
3. Tap her again. It goes red.

Run the tests with `python -m pytest`.

## Configuration

Set these in `.env` locally, or as environment variables in production. [.env.example](.env.example) lists them all.

| Variable | Needed in production | Purpose |
| --- | --- | --- |
| `DEMO_MODE` | `false` | Turns off practice events and simulated payment |
| `APP_NAME` | No, default `Latekey` | Name shown on every page and email |
| `APP_BASE_URL` | Yes | Public address, used in Stripe redirects and emails |
| `DATABASE_URL` | Yes | Postgres connection string |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Yes | Payment |
| `STRIPE_PRICE_ID` | Yes | The one-time price hosts pay |
| `EVENT_PRICE_CENTS` | No, default 1900 | The price shown on the site. Checkout refuses to start if Stripe's price differs |
| `RESEND_API_KEY`, `RESEND_FROM` | Yes | Passes, addresses and sign-in links, from a domain you've verified |
| `ADMIN_TOKEN` | Yes | Protects `POST /api/admin/run-now` |
| `JOB_INTERVAL_SECONDS` | No, default 60 | Time between checks for addresses to reveal and emails to send |

The app won't start with a live Stripe key if demo mode is on, or if the webhook secret, price ID or Resend key is missing.

## Deploy the preview

```bash
gcloud run deploy stubsnipe \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --max-instances 1 \
  --set-env-vars "DEMO_MODE=true,APP_BASE_URL=https://stubsnipe-579935012670.us-central1.run.app"
```

It scales to zero when idle, which resets its data.

## Deploy to production

Latekey runs on Google Cloud Run with a Postgres database such as Cloud SQL.

1. **Create the database.** Don't use SQLite here. Cloud Run's disk is in memory, so a restart would erase every guest list.
2. **Set up Stripe.** Create a product with a one-time price of $19 and copy its price ID.
3. **Set up Resend** and verify the domain you'll send from.
4. **Store the secrets** in Secret Manager under the names below, and give the service's account the Secret Manager Secret Accessor role. For Cloud SQL, the database URL looks like `postgresql+psycopg://USER:PASSWORD@/DB?host=/cloudsql/PROJECT:REGION:INSTANCE`, and the account also needs the Cloud SQL Client role.
5. **Deploy:**

   ```bash
   gcloud run deploy stubsnipe \
     --source . \
     --region us-central1 \
     --allow-unauthenticated \
     --min-instances 1 --max-instances 1 --no-cpu-throttling \
     --add-cloudsql-instances PROJECT:REGION:INSTANCE \
     --set-env-vars "DEMO_MODE=false,APP_BASE_URL=https://YOUR_DOMAIN,STRIPE_PRICE_ID=price_...,RESEND_FROM=Latekey <door@YOUR_DOMAIN>" \
     --set-secrets "DATABASE_URL=database-url:latest,STRIPE_SECRET_KEY=stripe-secret-key:latest,STRIPE_WEBHOOK_SECRET=stripe-webhook-secret:latest,RESEND_API_KEY=resend-api-key:latest,ADMIN_TOKEN=admin-token:latest"
   ```

   One instance has to stay on with CPU always allocated. The reveal runs inside the web process, so a sleeping server would miss it. This is billed around the clock.

6. **Add the Stripe webhook** at `https://YOUR_DOMAIN/webhook/stripe` for `checkout.session.completed` and `checkout.session.async_payment_succeeded`.
7. **Rehearse with Stripe test keys:** pay for an event, RSVP from another email address, wait for a reveal, then scan that pass with a phone.

## API

Host routes need a signed-in host and only ever reach their own events.

| Route | Who | What it does |
| --- | --- | --- |
| `POST /api/sign-in`, `POST /api/sign-out` | Host | Email a sign-in link, end the session |
| `POST /api/events` | Host | Save a flyer, not live yet |
| `GET /api/events/{id}`, `PUT /api/events/{id}` | Host | Read it, or edit it until doors open |
| `POST /api/events/{id}/checkout` | Host | Pay and go live |
| `POST /api/events/{id}/cancel` | Host | Cancel and email everyone |
| `POST /api/events/{id}/waitlist/promote` | Host | Let in whoever has waited longest |
| `POST /api/events/{id}/guests/{guest_id}/admit`, `.../remove` | Host | Let in or remove one person |
| `GET /api/events/{id}/guests.csv` | Host | Download the list |
| `POST /api/events/{id}/message` | Host | Email everyone who has a place |
| `POST /api/events/{id}/door-link` | Host | Make a door staff link, and stop the last one |
| `GET /api/events/{id}/door` | Host | The list a door phone keeps for when it's offline |
| `POST /api/events/{id}/checkin` | Host | Check a pass: `valid`, `already_scanned`, `waitlisted`, `cancelled`, `removed` or `invalid` |
| `GET /api/door/{key}/door`, `POST /api/door/{key}/checkin` | Door staff | The same two, through a door link |
| `GET /e/{slug}/flyer.png` | Anyone | The flyer as a picture. `?shape=link` gives the preview size |
| `GET /api/public/events/{slug}` | Anyone | What's on the flyer. Never the address |
| `POST /api/public/events/{slug}/rsvp` | Anyone | Join the list or the waitlist |
| `GET /api/pass/{token}/qr.png` | Pass holder | The QR code |
| `GET /api/pass/{token}/event.ics` | Pass holder | Calendar file |
| `POST /api/pass/{token}/cancel` | Pass holder | Give up a place |
| `POST /webhook/stripe` | Stripe | Payment confirmation |
| `POST /api/admin/run-now` | Operator | Run the reveal job now. Send `ADMIN_TOKEN` as `X-Admin-Token` |
| `GET /health` | Anyone | Health check |

Demo mode adds `POST /api/demo/start` and `POST /api/demo/reveal/{id}`, which return 404 in production.

[ARCHITECTURE.md](ARCHITECTURE.md) covers the design, security and known limits.

The door page uses [html5-qrcode](https://github.com/mebjas/html5-qrcode) to read the camera, under the Apache 2.0 license. Its license is in `app/static/vendor`.
