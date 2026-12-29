"""Duffel Flights API adapter. Docs: https://duffel.com/docs/api/offer-requests

Before using a live token, read the "Flight data" section of README.md. Duffel is built for
apps that sell flights: it bills searches that don't lead to bookings, and its agreement
restricts search-only use. Test tokens are free and return made-up flights.
"""

from datetime import datetime

import httpx

from app.providers.base import (
    FlightProvider,
    FlightQuery,
    Leg,
    Offer,
    ProviderError,
    RouteNotFound,
    clean_price,
)

SEARCH_URL = "https://api.duffel.com/air/offer_requests"


class DuffelProvider(FlightProvider):
    name = "duffel"

    def __init__(self, access_token: str, client: httpx.Client):
        self._client = client
        self._headers = {
            "Authorization": f"Bearer {access_token}",
            "Duffel-Version": "v2",
            "Accept": "application/json",
        }

    def search(self, query: FlightQuery) -> list[Offer]:
        slices = [_slice(query.origin, query.destination, query.depart_date)]
        if query.return_date:
            slices.append(_slice(query.destination, query.origin, query.return_date))
        # Always ask for connections too: one search then serves every set of rules.
        request = {
            "slices": slices,
            "passengers": [{"type": "adult"}],
            "cabin_class": "economy",
            "max_connections": 1,
        }
        raw_offers = self._post({"data": request})
        offers = [offer for raw in raw_offers if (offer := _parse_offer(raw))]
        if raw_offers and not offers:
            raise ProviderError("Duffel returned no readable USD offers")
        return offers

    def _post(self, body: dict) -> list[dict]:
        try:
            response = self._client.post(SEARCH_URL, json=body, headers=self._headers, timeout=30)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Duffel request failed ({type(exc).__name__})") from None
        if response.status_code == 422:
            raise RouteNotFound("We can't search that route or date. Check the airport codes.")
        if response.status_code not in (200, 201):
            raise ProviderError(f"Duffel returned HTTP {response.status_code}")
        try:
            return response.json()["data"]["offers"]
        except (ValueError, KeyError, TypeError):
            raise ProviderError("Duffel returned an unreadable response") from None


def _slice(origin: str, destination: str, day: str) -> dict[str, str]:
    return {"origin": origin, "destination": destination, "departure_date": day}


def _parse_offer(raw: dict) -> Offer | None:
    """Return None for an offer we can't read or price in USD, so one bad row is skipped."""
    try:
        if raw["total_currency"] != "USD":
            return None
        price = clean_price(float(raw["total_amount"]))
        segments = [segment for leg in raw["slices"] for segment in leg["segments"]]
        legs = tuple(_parse_leg(leg["segments"]) for leg in raw["slices"])
        carry_on = all(_has_carry_on(segment) for segment in segments)
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if price is None or not legs:
        return None
    # No booking_url: Duffel offers are booked through its API and have no public page.
    return Offer(price, legs, carry_on)


def _parse_leg(segments: list[dict]) -> Leg:
    first = segments[0]
    airline = first["marketing_carrier"]["name"]
    operator = first["operating_carrier"]["name"]
    if operator != airline:
        airline = f"{airline} (operated by {operator})"
    numbers = " / ".join(
        f"{s['marketing_carrier']['iata_code']} {s['marketing_carrier_flight_number']}"
        for s in segments
    )
    return Leg(airline, numbers, len(segments) - 1, datetime.fromisoformat(first["departing_at"]))


def _has_carry_on(segment: dict) -> bool:
    bags = segment["passengers"][0]["baggages"]
    return any(bag["type"] == "carry_on" and bag["quantity"] > 0 for bag in bags)
