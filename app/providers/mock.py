"""Demo provider: sample events with simulated prices. No network, no keys.

A price is a pure function of (event, time), so it needs no storage and past prices can be
recomputed for the landing-page sparklines.
"""

import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.providers.base import EventNotFound, EventProvider, PriceSnapshot

# .example is reserved (RFC 2606), so a demo link can never reach a real site.
DEMO_HOST = "demo.stubsnipe.example"
TICK_SECONDS = 60


@dataclass(frozen=True)
class DemoEvent:
    id: str
    name: str
    venue: str
    baseline: float

    @property
    def url(self) -> str:
        return f"https://{DEMO_HOST}/events/{self.id}"


DEMO_EVENTS = (
    DemoEvent("don-toliver-austin", "Don Toliver — Austin", "Moody Center, Austin, TX", 118),
    DemoEvent("travis-scott-dallas", "Travis Scott — Dallas", "AT&T Stadium, Arlington, TX", 236),
    DemoEvent("barcelona-real-madrid", "FC Barcelona vs. Real Madrid", "Camp Nou, Barcelona", 412),
)


class MockProvider(EventProvider):
    name = "mock"

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._events = {event.id: event for event in DEMO_EVENTS}
        self._forced: dict[str, float] = {}

    def parse_url(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.hostname != DEMO_HOST:
            return None
        event_id = parts.path.removeprefix("/events/").strip("/")
        return event_id if event_id in self._events else None

    def fetch(self, external_id: str) -> PriceSnapshot:
        event = self._events.get(external_id)
        if event is None:
            raise EventNotFound("No such demo event")
        price = self._forced.pop(external_id, None)
        if price is None:
            price = self._price_at(event, self._clock())
        return PriceSnapshot(event.name, event.venue, price)

    def force_next_price(self, external_id: str, price: float) -> None:
        """Make the next fetch return `price`. Applies once."""
        self._forced[external_id] = price

    def history(self, event: DemoEvent, points: int = 48, step_seconds: int = 1800) -> list[float]:
        """Simulated prices up to now, oldest first."""
        now = self._clock()
        return [self._price_at(event, now - i * step_seconds) for i in reversed(range(points))]

    @staticmethod
    def _price_at(event: DemoEvent, timestamp: float) -> float:
        """Baseline plus slow drift plus per-minute jitter. Always within 9% of baseline."""
        tick = int(timestamp // TICK_SECONDS)
        rng = random.Random(f"{event.id}:{tick}")
        phase = random.Random(event.id).uniform(0, math.tau)
        hours = timestamp / 3600
        drift = 0.05 * math.sin(hours / 3 + phase) + 0.02 * math.sin(hours * 1.7 + phase)
        return float(round(event.baseline * (1 + drift + rng.uniform(-0.015, 0.015))))
