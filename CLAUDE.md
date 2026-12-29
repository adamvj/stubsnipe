# Latekey

Guest lists for events with a secret address: RSVPs, a timed reveal by email, and single-use QR passes scanned from a phone's browser. The repository and the Cloud Run service are still called `stubsnipe`. Hosts pay $19 per event through Stripe. README.md covers setup and deployment, ARCHITECTURE.md covers design.

## Commands

```bash
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
python -m pytest
```

Use `python -m` inside `.venv`. Without `--reload-dir app`, the reloader also watches `.venv` and can restart in a loop.

## Rules that must hold

- **The address never leaves early.** Only confirmed or checked-in guests see it, and only once `reveal_at` has passed. The server decides, never the page.
- **Public pages get a `PublicEvent`, never an `Event`.**
- **A pass goes to its owner's inbox and nowhere else.** An RSVP response has `pass_url` only in demo mode. The door list holds hashes, and the door staff link never shows an address or email.
- **A pass works once.** `Database.check_in` is a single conditional `UPDATE`. Don't split it into a read and a write.
- **The same `scan_id` is a retry, not a second entry.**
- **An edit never moves a reveal that has happened.** It re-sends the address instead.
- **RSVPs take turns.** `Database.rsvp` writes to the event's row before it counts. Keep that first.
- **An email is owed until it's sent.** Set the `*_sent_at` column only after sending.
- **Load events through `own_event`,** so hosts can't reach each other's.
- **Never log a pass, a sign-in link or an address.** Log guest IDs.
- **Always verify Stripe's signature.**
- **Don't claim passes can't be shared.** Each one works once. That's the promise.
- **New columns must be nullable or have a default,** so `init_schema` can add them to an existing database.
- **Guests' details are erased after 30 days.** The privacy page promises it.
- **The product name comes from `APP_NAME`.**

## The look

The mark is a key cut from the same black bars that hide the address. Photocopied flyers on colored paper, stuck to a dark wall. The address is blacked out until the reveal.

- League Gothic is for titles, big numbers and main buttons. Schibsted Grotesk is for everything else.
- Green and red mean "let them in" and "don't". Don't use them for anything else.
- Colors live at the top of `static/site.css`. The emails in `notifier.py` repeat them, because email can't use a stylesheet.
- Phones and desktops get different layouts. Below 58rem the host's main buttons are docked to the bottom of the screen. Keep anything tappable at least 40px tall, and check 320px wide.
- `flyers.py` redraws the flyer with Pillow. Keep it looking like the page.
- Title sizes are set in `templates/_flyer.html` and repeated in `static/app.js` for the live preview.

Run the tests before committing. Add one for any change to RSVPs, the reveal, passes, the door, payment or sign-in.
