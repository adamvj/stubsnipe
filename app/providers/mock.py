"""Demo provider: three routes with simulated flights and prices. No network, no keys.

Each route always has five flights, and the cheapest ones break common rules (a connection,
no carry-on, a very early departure). That makes the demo show the filter doing its job.
Prices are a pure function of (route, time), so past prices can be recomputed for charts.
"""

import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.providers.base import (
    FlightProvider,
    FlightQuery,
    FlightRules,
    Leg,
    Offer,
    RouteNotFound,
    cheapest_match,
)

TICK_SECONDS = 60
ROUND_TRIP_MULTIPLIER = 1.85


@dataclass(frozen=True)
class DemoRoute:
    origin: str
    destination: str
    cities: str
    baseline: float  # one way, nonstop with a carry-on
    airline: tuple[str, str]
    budget_airline: tuple[str, str]
    days_ahead: int
    trip_days: int | None
    rules: FlightRules

    def preset(self, today: date) -> FlightQuery:
        """The example search offered on the landing page. Always in the future."""
        depart = today + timedelta(days=self.days_ahead)
        back = depart + timedelta(days=self.trip_days) if self.trip_days else None
        return FlightQuery(
            self.origin,
            self.destination,
            depart.isoformat(),
            back.isoformat() if back else None,
        )


FRONTIER = ("Frontier Airlines", "F9")
DEMO_ROUTES = (
    DemoRoute("AUS", "CUN", "Austin to Cancún", 214, ("American Airlines", "AA"), FRONTIER,
              days_ahead=60, trip_days=5,
              rules=FlightRules(nonstop_only=True, include_carry_on=True)),
    DemoRoute("AUS", "JFK", "Austin to New York", 189, ("Delta Air Lines", "DL"), FRONTIER,
              days_ahead=45, trip_days=None,
              rules=FlightRules(nonstop_only=True, earliest_depart_hour=7, latest_depart_hour=12)),
    DemoRoute("DFW", "LAX", "Dallas to Los Angeles", 142, ("American Airlines", "AA"), FRONTIER,
              days_ahead=30, trip_days=3,
              rules=FlightRules(include_carry_on=True)),
)  # fmt: skip


@dataclass(frozen=True)
class DemoFlight:
    price_factor: float
    stops: int
    carry_on: bool
    hour: int
    minute: int
    number: int
    budget: bool = False


DEMO_FLIGHTS = (
    DemoFlight(1.00, 0, True, 8, 15, 1482),
    DemoFlight(1.08, 0, True, 17, 40, 2217),
    DemoFlight(0.80, 0, False, 6, 5, 1093, budget=True),
    DemoFlight(0.72, 1, True, 13, 20, 684),
    DemoFlight(0.55, 1, False, 5, 30, 2751, budget=True),
)


class MockProvider(FlightProvider):
    name = "mock"

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._routes = {(r.origin, r.destination): r for r in DEMO_ROUTES}
        self._forced: dict[FlightQuery, Offer] = {}

    def search(self, query: FlightQuery) -> list[Offer]:
        offers = self._offers_at(query, self._clock())
        if forced := self._forced.pop(query, None):
            offers.append(forced)
        return offers

    def force_next_match(self, query: FlightQuery, rules: FlightRules, price: float) -> None:
        """Add one flight that fits `rules` at `price` to the next search only."""
        hour = next(
            (h for h in (rules.earliest_depart_hour, rules.latest_depart_hour) if h is not None), 9
        )
        flight = DemoFlight(1, 0, True, hour, 0, 1776)
        self._forced[query] = self._offer(self._route(query), query, flight, price)

    def history(
        self, query: FlightQuery, rules: FlightRules, points: int = 48, step_seconds: int = 1800
    ) -> list[float | None]:
        """Simulated lowest matching price up to now, oldest first."""
        now = self._clock()
        return [
            cheapest_match(self._offers_at(query, now - i * step_seconds), rules).lowest_price
            for i in reversed(range(points))
        ]

    def _route(self, query: FlightQuery) -> DemoRoute:
        route = self._routes.get((query.origin, query.destination))
        if route is None:
            known = ", ".join(f"{r.origin} to {r.destination}" for r in DEMO_ROUTES)
            raise RouteNotFound(f"The demo only has these routes: {known}.")
        return route

    def _offers_at(self, query: FlightQuery, timestamp: float) -> list[Offer]:
        route = self._route(query)
        level = route.baseline * _market(route, timestamp)
        if query.return_date:
            level *= ROUND_TRIP_MULTIPLIER
        return [
            self._offer(route, query, flight, float(round(level * flight.price_factor)))
            for flight in DEMO_FLIGHTS
        ]

    @staticmethod
    def _offer(route: DemoRoute, query: FlightQuery, flight: DemoFlight, price: float) -> Offer:
        airline, code = route.budget_airline if flight.budget else route.airline

        def leg(day: str, hour: int, minute: int, number: int) -> Leg:
            departs = datetime.fromisoformat(day).replace(hour=hour, minute=minute)
            return Leg(airline, f"{code} {number}", flight.stops, departs)

        legs = [leg(query.depart_date, flight.hour, flight.minute, flight.number)]
        if query.return_date:
            legs.append(leg(query.return_date, 15, 25, flight.number + 1))
        return Offer(price, tuple(legs), flight.carry_on)


def _market(route: DemoRoute, timestamp: float) -> float:
    """Slow drift plus per-minute jitter. Always within 9% of 1."""
    key = f"{route.origin}{route.destination}"
    rng = random.Random(f"{key}:{int(timestamp // TICK_SECONDS)}")
    phase = random.Random(key).uniform(0, math.tau)
    hours = timestamp / 3600
    drift = 0.05 * math.sin(hours / 3 + phase) + 0.02 * math.sin(hours * 1.7 + phase)
    return 1 + drift + rng.uniform(-0.015, 0.015)
