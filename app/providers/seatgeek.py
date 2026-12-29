"""SeatGeek Platform API adapter. Docs: https://platform.seatgeek.com"""

import re
from urllib.parse import urlsplit

import httpx

from app.providers.base import EventProvider, PriceSnapshot, clean_price, get_json, host_matches


class SeatGeekProvider(EventProvider):
    name = "seatgeek"

    def __init__(self, client_id: str, client: httpx.Client):
        self._client_id = client_id
        self._client = client

    def parse_url(self, url: str) -> str | None:
        """Event pages end in the numeric id, e.g. seatgeek.com/<slug>/concert/6123456."""
        parts = urlsplit(url)
        if not host_matches(parts.hostname, "seatgeek.com"):
            return None
        match = re.search(r"/(\d+)/?$", parts.path)
        return match.group(1) if match else None

    def fetch(self, external_id: str) -> PriceSnapshot:
        event = get_json(
            self._client,
            "SeatGeek",
            f"https://api.seatgeek.com/2/events/{external_id}",
            {"client_id": self._client_id},
        )
        return PriceSnapshot(
            event_name=event.get("title") or f"SeatGeek event {external_id}",
            venue=(event.get("venue") or {}).get("name"),
            # Null when there are no listings, or when this client_id isn't cleared for pricing.
            lowest_price=clean_price((event.get("stats") or {}).get("lowest_price")),
        )
