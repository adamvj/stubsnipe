# StubSnipe

Ticket price alerts. Customers pay $5 per watch and get one email when the lowest price reaches their target. README.md covers setup and deployment, ARCHITECTURE.md covers design.

## Commands

```bash
python -m uvicorn app.main:app --reload --reload-dir app --port 8080
python -m pytest
```

Use `python -m` inside `.venv`. Without `--reload-dir app`, the reloader also watches `.venv` and can restart in a loop.

## Rules that must hold

- **An unknown price is `None`, never `0`.** It is recorded as `missing_price` and can't trigger an alert.
- **One alert per watch.** State changes are single `UPDATE ... WHERE status = <expected>` statements in `db.py`. Don't split them into a read and a write.
- **A paid alert is never dropped.** `notified_at` stays empty until the email is sent, and the watcher retries until then.
- **Don't charge for a watch that can't be priced.**
- **One failing event must not stop the others** in a polling cycle.
- **Verify Stripe webhook signatures** against the raw request body.
- **Keep secrets out of logs and errors.** Provider keys travel in query strings, so never log a request URL.
- **Parse customer URLs, never fetch them.**

Run the tests before committing. Add one for any change to triggering, payment or alert delivery.
