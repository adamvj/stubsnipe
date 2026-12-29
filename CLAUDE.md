# StubSnipe

Flight alerts with strict rules. Customers pay $5 per watch and get one email when a flight fits every rule within their price limit. README.md covers setup and deployment, ARCHITECTURE.md covers design.

## Commands

```bash
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
python -m pytest
```

Use `python -m` inside `.venv`. Without `--reload-dir app`, the reloader also watches `.venv` and can restart in a loop.

## Rules that must hold

- **Filter first, then compare prices.** A cheap flight that breaks a rule must never trigger an alert or appear as the price. All matching goes through `cheapest_match` in `providers/base.py`.
- **No match is `None`, never `0`.** It is recorded as `missing_price` and can't trigger an alert.
- **One alert per watch.** State changes are single `UPDATE ... WHERE status = <expected>` statements in `db.py`. Don't split them into a read and a write.
- **A paid alert is never dropped.** `notified_at` stays empty until the email is sent, and the watcher retries for 23 hours.
- **Don't charge for a route with no flights on sale.** "Nothing fits yet" is fine to sell.
- **One failing search must not stop the others** in a polling cycle.
- **Searches cost money.** Watches on the same route and dates share one search per cycle, and watches end after departure.
- **Verify Stripe webhook signatures** against the raw request body.
- **Keep secrets out of logs and errors.** Never log a provider URL or header.
- **The product name comes from `APP_NAME`.** Don't write it into templates or emails.

## The look

The site is painted like a 1970s airliner: white fuselage, magenta, tangerine and marigold stripes, indigo text, sky blue behind.

- On the landing page each window is a flight. A broken rule pulls its shade down and says why.
- On the watch page, price is altitude. The plane comes down as the price falls, and the marigold strip is everything within the customer's limit.
- Shrikhand is for headings, prices and buttons. Schibsted Grotesk is for everything else.
- Colors live at the top of `static/site.css`. The alert email in `notifier.py` repeats them, because email can't use a stylesheet.
- `home.js` copies the rules in `providers/base.py` for display. Change both together.

Run the tests before committing. Add one for any change to matching, triggering, payment or alert delivery.
