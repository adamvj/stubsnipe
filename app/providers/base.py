"""The provider contract, and the rule matching that sits on top of it.

Providers only search. Deciding which flights fit a customer's rules happens here, once, so
every source is filtered the same way and watches on one route can share a search.
"""

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal


class ProviderError(Exception):
    """A search failed. Messages are safe to log and never contain a URL or key."""


class RouteNotFound(ProviderError):
    """The provider can't search this route or date. The message is shown to the customer."""


@dataclass(frozen=True)
class FlightQuery:
    """What gets searched. Hashable, so it doubles as the cache key within a poll cycle."""

    origin: str
    destination: str
    depart_date: str  # YYYY-MM-DD
    return_date: str | None = None


@dataclass(frozen=True)
class Leg:
    """One direction of travel, which may include connections."""

    airline: str
    flight_number: str
    stops: int
    departs_at: datetime  # local time at the departure airport

    def __str__(self) -> str:
        stops = "nonstop" if self.stops == 0 else f"{self.stops} stop{'s' * (self.stops > 1)}"
        when = f"{self.departs_at:%a %b} {self.departs_at.day}, {clock(self.departs_at)}"
        return f"{self.airline} {self.flight_number}, {stops}, departs {when}"


@dataclass(frozen=True)
class Offer:
    price: float  # total for one adult, both directions if it's a round trip
    legs: tuple[Leg, ...]  # outbound first
    carry_on: bool  # included in the price on every flight
    booking_url: str | None = None

    @property
    def summary(self) -> str:
        return ". Return: ".join(str(leg) for leg in self.legs)


@dataclass(frozen=True)
class FlightRules:
    nonstop_only: bool = False
    include_carry_on: bool = False
    earliest_depart_hour: int | None = None
    latest_depart_hour: int | None = None

    def allow(self, offer: Offer) -> bool:
        """Stops apply in both directions. The departure window applies to the outbound flight."""
        if self.nonstop_only and any(leg.stops for leg in offer.legs):
            return False
        if self.include_carry_on and not offer.carry_on:
            return False
        departs = offer.legs[0].departs_at
        minutes = departs.hour * 60 + departs.minute
        if self.earliest_depart_hour is not None and minutes < self.earliest_depart_hour * 60:
            return False
        return self.latest_depart_hour is None or minutes <= self.latest_depart_hour * 60

    @property
    def labels(self) -> list[str]:
        labels = []
        if self.nonstop_only:
            labels.append("Nonstop only")
        if self.include_carry_on:
            labels.append("Carry-on included")
        earliest, latest = self.earliest_depart_hour, self.latest_depart_hour
        if earliest is not None and latest is not None:
            labels.append(f"Departs {hour_label(earliest)} to {hour_label(latest)}")
        elif earliest is not None:
            labels.append(f"Departs {hour_label(earliest)} or later")
        elif latest is not None:
            labels.append(f"Departs by {hour_label(latest)}")
        return labels


@dataclass(frozen=True)
class PriceSnapshot:
    """The cheapest flight that fits the rules, or why there isn't one."""

    lowest_price: float | None  # None means "nothing fits", never zero
    summary: str | None
    booking_url: str | None
    raw_status: Literal["matched", "no_match", "no_offers"]


def cheapest_match(offers: list[Offer], rules: FlightRules) -> PriceSnapshot:
    """Filter first, then compare prices, so a cheap flight that breaks a rule never counts."""
    allowed = [o for o in offers if rules.allow(o) and clean_price(o.price) is not None]
    if not allowed:
        return PriceSnapshot(None, None, None, "no_match" if offers else "no_offers")
    best = min(allowed, key=lambda offer: offer.price)
    return PriceSnapshot(best.price, best.summary, best.booking_url, "matched")


class FlightProvider(ABC):
    name: str

    @abstractmethod
    def search(self, query: FlightQuery) -> list[Offer]:
        """Return every offer for the route and dates, or raise ProviderError."""


def clean_price(value: Any) -> float | None:
    """Turn a provider's price into a positive float, or None if it isn't a usable price."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def hour_label(hour: int) -> str:
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def clock(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment:%M} {'AM' if moment.hour < 12 else 'PM'}"
