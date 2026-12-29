"""The core loop: fetch a price, record it, compare it with the target, alert once."""

import logging
import threading
from datetime import timedelta

from app.db import Database
from app.models import PollSummary, Watch
from app.notifier import Notifier
from app.providers import ProviderRegistry
from app.providers.base import PriceSnapshot, ProviderError

logger = logging.getLogger("stubsnipe.watcher")

# Resend remembers idempotency keys for 24 hours, so retrying for longer could double-send.
ALERT_RETRY_WINDOW = timedelta(hours=23)

FetchCache = dict[tuple[str, str], PriceSnapshot | ProviderError]


class Watcher:
    def __init__(self, db: Database, providers: ProviderRegistry, notifier: Notifier):
        self._db = db
        self._providers = providers
        self._notifier = notifier
        # The scheduler and the HTTP endpoints share this object across threads.
        self._lock = threading.Lock()

    def poll_all(self) -> PollSummary:
        """Check every active watch, then send any alert that hasn't gone out."""
        with self._lock:
            summary = PollSummary()
            cache: FetchCache = {}  # one request per event per cycle, however many watch it
            for watch in self._db.active_watches():
                self._check_safely(watch, summary, cache)
            self._deliver_alerts()
        logger.info("Poll finished: %s", summary)
        return summary

    def poll_one(self, watch_id: str) -> PollSummary:
        with self._lock:
            return self._poll_one(watch_id)

    def simulate_drop(self, watch: Watch) -> PollSummary:
        """Demo only: force one price below target, then run the ordinary check.

        Both steps share the lock so no other watch on the same event sees the forced price.
        """
        mock = self._providers.mock
        if mock is None or watch.event_provider != "mock":
            raise ProviderError("Only demo events can be simulated")
        with self._lock:
            mock.force_next_price(
                watch.event_external_id, max(0.01, round(watch.target_price * 0.92, 2))
            )
            return self._poll_one(watch.id)

    def _poll_one(self, watch_id: str) -> PollSummary:
        summary = PollSummary()
        watch = self._db.get_watch(watch_id)
        if watch and watch.status == "active":
            self._check_safely(watch, summary, {})
            self._deliver_alerts()
        return summary

    def _check_safely(self, watch: Watch, summary: PollSummary, cache: FetchCache) -> None:
        """Contain any failure to this one watch."""
        summary.checked += 1
        try:
            price = self._fetch(watch, cache).lowest_price
            self._db.record_check(watch.id, price, "missing_price" if price is None else "ok")
            # The price guard matters: without it, an older last_seen_price could trigger here.
            if price is not None and self._db.trigger(watch.id):
                summary.triggered += 1
                logger.info("Watch %s hit its target", watch.id)
        except ProviderError as exc:
            summary.errors += 1
            logger.warning("Check failed for watch %s: %s", watch.id, exc)
            self._record_error(watch)
        except Exception:
            summary.errors += 1
            logger.exception("Unexpected failure on watch %s", watch.id)
            self._record_error(watch)

    def _fetch(self, watch: Watch, cache: FetchCache) -> PriceSnapshot:
        key = (watch.event_provider, watch.event_external_id)
        if key not in cache:
            try:
                cache[key] = self._providers.get(watch.event_provider).fetch(key[1])
            except ProviderError as exc:
                cache[key] = exc
        result = cache[key]
        if isinstance(result, ProviderError):
            raise result
        return result

    def _record_error(self, watch: Watch) -> None:
        try:
            self._db.record_check(watch.id, None, "error")
        except Exception:
            logger.exception("Could not record the failed check for watch %s", watch.id)

    def _deliver_alerts(self) -> None:
        """Send every alert still owed, including ones whose email failed last cycle."""
        for watch in self._db.unsent_alerts(ALERT_RETRY_WINDOW):
            try:
                self._notifier.send_price_drop(watch)
                self._db.mark_notified(watch.id)
            except Exception:
                logger.exception("Alert for watch %s failed; retrying next cycle", watch.id)
