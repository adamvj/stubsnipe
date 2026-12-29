"""The core loop: search, apply the rules, compare with the budget, alert once."""

import logging
import threading
from datetime import timedelta

from app.db import Database
from app.models import PollSummary, Watch
from app.notifier import Notifier
from app.providers.base import (
    FlightProvider,
    FlightQuery,
    Offer,
    ProviderError,
    cheapest_match,
)
from app.providers.mock import MockProvider

logger = logging.getLogger("stubsnipe.watcher")

# Resend remembers idempotency keys for 24 hours, so retrying for longer could double-send.
ALERT_RETRY_WINDOW = timedelta(hours=23)

SearchCache = dict[FlightQuery, list[Offer] | ProviderError]


class Watcher:
    def __init__(self, db: Database, provider: FlightProvider | None, notifier: Notifier):
        self._db = db
        self._provider = provider
        self._notifier = notifier
        # The scheduler and the HTTP endpoints share this object across threads.
        self._lock = threading.Lock()

    def poll_all(self) -> PollSummary:
        """Check every active watch, then send any alert that hasn't gone out."""
        with self._lock:
            summary = PollSummary()
            if expired := self._db.expire_departed():
                logger.info("Ended %d watches whose flights have departed", expired)
            # One search per route and dates each cycle, however many watches and rules share it.
            cache: SearchCache = {}
            for watch in self._db.active_watches():
                self._check_safely(watch, summary, cache)
            self._deliver_alerts()
        logger.info("Poll finished: %s", summary)
        return summary

    def poll_one(self, watch_id: str) -> PollSummary:
        with self._lock:
            return self._poll_one(watch_id)

    def simulate_drop(self, watch: Watch) -> PollSummary:
        """Demo only: add one cheap flight that fits the rules, then run the ordinary check.

        Both steps share the lock so no other watch on the same route sees that flight.
        """
        if not isinstance(self._provider, MockProvider):
            raise ProviderError("Only demo flights can be simulated")
        with self._lock:
            price = max(0.01, round(watch.max_price * 0.92, 2))
            self._provider.force_next_match(watch.query, watch.rules, price)
            return self._poll_one(watch.id)

    def _poll_one(self, watch_id: str) -> PollSummary:
        summary = PollSummary()
        watch = self._db.get_watch(watch_id)
        if watch and watch.status == "active":
            self._check_safely(watch, summary, {})
            self._deliver_alerts()
        return summary

    def _check_safely(self, watch: Watch, summary: PollSummary, cache: SearchCache) -> None:
        """Contain any failure to this one watch."""
        summary.checked += 1
        try:
            found = cheapest_match(self._search(watch, cache), watch.rules)
            self._db.record_check(watch.id, found)
            # The price guard matters: without it, an older last_seen_price could trigger here.
            if found.lowest_price is not None and self._db.trigger(watch.id):
                summary.triggered += 1
                logger.info("Watch %s found a flight", watch.id)
        except ProviderError as exc:
            summary.errors += 1
            logger.warning("Check failed for watch %s: %s", watch.id, exc)
            self._record_error(watch)
        except Exception:
            summary.errors += 1
            logger.exception("Unexpected failure on watch %s", watch.id)
            self._record_error(watch)

    def _search(self, watch: Watch, cache: SearchCache) -> list[Offer]:
        if self._provider is None or watch.provider != self._provider.name:
            raise ProviderError(f"Provider '{watch.provider}' is not configured")
        if watch.query not in cache:
            try:
                cache[watch.query] = self._provider.search(watch.query)
            except ProviderError as exc:
                cache[watch.query] = exc
        result = cache[watch.query]
        if isinstance(result, ProviderError):
            raise result
        return result

    def _record_error(self, watch: Watch) -> None:
        try:
            self._db.record_check(watch.id, None)
        except Exception:
            logger.exception("Could not record the failed check for watch %s", watch.id)

    def _deliver_alerts(self) -> None:
        """Send every alert still owed, including ones whose email failed last cycle."""
        for watch in self._db.unsent_alerts(ALERT_RETRY_WINDOW):
            try:
                self._notifier.send_flight_alert(watch)
                self._db.mark_notified(watch.id)
            except Exception:
                logger.exception("Alert for watch %s failed; retrying next cycle", watch.id)
