"""Ticketmaster Discovery API adapter (metadata only).

Discovery is a catalog API: names, dates, venues and links. It has no seat-level or resale
listings. Some events carry `priceRanges`, but that is a face-value range rather than the
cheapest ticket on sale, so using it could fire a false alert. This adapter therefore always
reports the price as unknown, and the app refuses to charge for a watch it can't price.
"""

import re
from urllib.parse import urlsplit

import httpx

from app.providers.base import EventProvider, PriceSnapshot, get_json, host_matches


class TicketmasterProvider(EventProvider):
    name = "ticketmaster"

    def __init__(self, api_key: str, client: httpx.Client):
        self._api_key = api_key
        self._client = client

    def parse_url(self, url: str) -> str | None:
        """Event pages look like ticketmaster.com/<slug>/event/<id>."""
        parts = urlsplit(url)
        if not host_matches(parts.hostname, "ticketmaster.com"):
            return None
        match = re.search(r"/event/([A-Za-z0-9_-]+)/?$", parts.path)
        return match.group(1) if match else None

    def fetch(self, external_id: str) -> PriceSnapshot:
        event = get_json(
            self._client,
            "Ticketmaster",
            f"https://app.ticketmaster.com/discovery/v2/events/{external_id}.json",
            {"apikey": self._api_key},
        )
        venues = (event.get("_embedded") or {}).get("venues") or [{}]
        return PriceSnapshot(
            event_name=event.get("name") or f"Ticketmaster event {external_id}",
            venue=venues[0].get("name"),
            lowest_price=None,
        )
