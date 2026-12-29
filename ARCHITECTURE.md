# Architecture

Latekey is one FastAPI process. It serves the pages, the API and the Stripe webhook, and runs a job every minute that reveals addresses and sends email.

## Flow

```mermaid
sequenceDiagram
    actor Host
    actor Guest
    participant App as FastAPI
    participant DB as Database
    participant Stripe
    participant Job as Every minute
    participant Resend

    Host->>App: POST /api/events
    App->>DB: save as pending_payment
    Host->>Stripe: pay $19
    Stripe->>App: signed webhook
    App->>DB: pending_payment to live

    Guest->>App: RSVP
    App->>DB: confirmed if there's room, else waitlisted
    App->>Resend: pass link, no address
    Resend-->>Guest: pass

    Job->>DB: which events are due?
    loop each confirmed guest without the address
        Job->>Resend: address and QR code (idempotency key)
        Resend-->>Guest: email
        Job->>DB: set reveal_sent_at
    end

    Guest->>Host: shows QR code
    Host->>App: POST checkin
    App->>DB: confirmed to checked_in, if still confirmed
    App-->>Host: green, or red and why
```

## Modules

| Module | Responsibility |
| --- | --- |
| `main.py` | Wiring, scheduler lifespan, routes, who may see what |
| `events.py` | RSVPs, the reveal job, the email queue, the door |
| `db.py` | Schema and every query, including the state changes |
| `accounts.py` | Host sessions and single-use sign-in links |
| `payments.py` | Checkout and webhooks |
| `passes.py` | QR codes and pass hashes |
| `flyers.py` | Flyer pictures for stories, printing and link previews |
| `notifier.py` | Email content and sending |
| `models.py` | Validated input and output, event times |
| `templates/`, `static/` | Pages, styles, scripts and fonts |

## Guest states

```mermaid
stateDiagram-v2
    [*] --> confirmed: RSVP with room
    [*] --> waitlisted: RSVP when full
    waitlisted --> confirmed: host lets them in
    confirmed --> checked_in: scanned
    confirmed --> cancelled: can't come
    waitlisted --> cancelled: can't come
    confirmed --> removed: host removes
    waitlisted --> removed: host removes
    cancelled --> confirmed: RSVPs again
    cancelled --> waitlisted: RSVPs again, full
```

## Rules under concurrency

| Rule | How it holds |
| --- | --- |
| Never more RSVPs confirmed than capacity | Each RSVP starts by writing to its event's row, so RSVPs for one event take turns. The count and the insert happen in that same transaction |
| A pass lets in one person | One `UPDATE` that only matches while the guest is `confirmed`. If two phones scan together, one row changes and the other phone sees `already_scanned` |
| A lost reply doesn't turn a guest away | Every scan carries a `scan_id`. The same ID again is a retry and stays green. A new ID is a second attempt and goes red |
| Everyone gets the address, once | `reveal_sent_at` stays empty until the email is accepted, and failures are retried for 23 hours. Resend drops repeats by idempotency key |
| An edit can't take back a reveal | An edit only saves if the event is still on the side of the reveal that the host was looking at. After it, `reveal_at` is never changed |
| A message goes to whoever had a place when it was sent | Posting it sets `message_due_at` on those guests in the same transaction. Each is cleared once their email is sent |
| Two hosts' devices can't promote one guest twice | The `UPDATE` only matches while the guest is `waitlisted`. If it misses, the next in line is tried |
| Paying twice is safe | An open checkout is reused, and going live only matches `pending_payment` |

With approval on, every RSVP starts as `waitlisted`, whatever the capacity. A removed guest can't RSVP again with the same email.

A host can promote beyond capacity on purpose, to cover no-shows.

## Keeping the address secret

- **Public pages are built from `PublicEvent`,** which has no field for the address, the instructions or the payment note. A test fails if anyone adds a field.
- **The pass page checks the clock and the guest's status on the server.** Before the reveal, the address isn't in the page at all.
- **The blacked-out bars are the same for every event,** so their length gives nothing away.
- **The pass is only ever sent by email.** If RSVPs returned it, anyone could type a friend's address and get their pass.
- **Flyer pictures are drawn from `PublicEvent` too,** so a shared image can't contain the address.
- **Someone else's event returns 404,** the same as one that doesn't exist.
- **Links are secrets.** Pages send no referrer to other sites, and the server keeps no access log. Cloud Run's own request log does record paths, and only the project's members can read it.

## The door

The server decides who gets in. To keep working without a signal, the page also holds a list of names, statuses and SHA-256 hashes of passes. The hashes can check a pass but can't be turned back into one.

1. Each scan is sent to the server, with a 4 second limit.
2. If there's no answer, the phone checks its own list, marks the guest as inside and queues the scan. The queue survives a reload or an expired sign-in.
3. When the signal returns, the queue is sent with the original `scan_id`s.
4. If the server had already let that guest in elsewhere, the phone says so by name.

A door link gives staff the same page through a random key. It shows names and statuses, never the address or an email. Replacing the link stops the old one, and every link stops when the event ends.

The page has to be opened while online. The list refreshes every 8 seconds.

## Accounts and payment

- **An email address alone never signs anyone in.** Hosts open a single-use link that lasts 15 minutes. The link shows a button, because mail scanners open links by themselves. Tokens are stored as hashes.
- **Webhooks are verified** against Stripe's signature. Coming back from Stripe also checks the payment directly, so hosts don't wait for the webhook.
- **The price is checked** against `STRIPE_PRICE_ID`, so the site can't show one price and charge another.

## Abuse and privacy

- **RSVPs are limited** to 20 an hour per event from one connection, and sign-in links and demos to 30. The counts live in memory, so they reset on a restart. A determined attacker with many addresses could still fill a list. Approval mode is the answer to that.
- **Guests' details are erased** 30 days after the event: names, emails and passes. The headcount stays.
- **Exported lists are escaped,** because a guest could type a spreadsheet formula as their name.

## Tradeoffs

**SQLite or Postgres.** SQLite needs no setup and suits the demo. Cloud Run's disk is wiped whenever an instance stops, so real events need Postgres. The tests pass on both.

**In-process job or a queue.** One process is easy to run and follow, but it must stay awake. A reveal can be up to a minute late, plus the time to send. Emails go out one at a time, so split them into batches before taking on events with thousands of guests.

**Paying hosts directly or staying out of it.** Handling cover charges would mean Stripe Connect, payouts and refunds. A payment note avoids all of that.

**Hand-written CSS or a framework.** One stylesheet, no build step, and nothing loaded from other sites.

## Known limits

- An RSVP takes a place before the email address is proved real. Hosts can remove fakes or turn on approval.
- A check-in can't be undone.
- Cancelling doesn't refund the host.
- Flyer pictures leave out emoji and scripts the font doesn't have.
- Starting up adds missing columns to an older database. Renaming or changing a column still needs a proper migration.
