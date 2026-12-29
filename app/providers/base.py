"""The contract every ticket source implements, and the HTTP helper the real ones share."""

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import httpx


class ProviderError(Exception):
    """A lookup failed. Messages are safe to log: they never contain a URL or key."""


class EventNotFound(ProviderError):
    """The provider answered, but has no such event."""


@dataclass(frozen=True)
class PriceSnapshot:
    """What a provider knows about an event right now."""

    event_name: str
    venue: str | None
    lowest_price: float | None  # None means "unknown", never zero


class EventProvider(ABC):
    name: str

    @abstractmethod
    def parse_url(self, url: str) -> str | None:
        """Return this provider's event id, or None if the URL isn't one of ours."""

    @abstractmethod
    def fetch(self, external_id: str) -> PriceSnapshot:
        """Return the current snapshot, or raise ProviderError."""


def clean_price(value: Any) -> float | None:
    """Turn a provider's price into a positive float, or None if it isn't a usable price."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def host_matches(host: str | None, domain: str) -> bool:
    return host is not None and (host == domain or host.endswith(f".{domain}"))


def get_json(client: httpx.Client, label: str, url: str, params: dict[str, str]) -> dict:
    """GET a JSON object.

    Keys travel in `params`, and httpx exceptions carry the full URL, so every failure is
    re-raised `from None` with a message that leaves the URL out.
    """
    try:
        response = client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise ProviderError(f"{label} request failed ({type(exc).__name__})") from None
    if response.status_code == 404:
        raise EventNotFound(f"{label} has no such event")
    if response.status_code != 200:
        raise ProviderError(f"{label} returned HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ProviderError(f"{label} returned an unreadable response")
    return body
