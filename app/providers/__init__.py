"""Chooses the flight source. To add one, write a FlightProvider and return it here."""

import httpx

from app.config import Settings
from app.providers.base import FlightProvider
from app.providers.duffel import DuffelProvider
from app.providers.mock import MockProvider


def build_provider(settings: Settings) -> FlightProvider | None:
    """Simulated flights in demo mode, otherwise Duffel if it's configured."""
    if settings.demo_mode:
        return MockProvider()
    if settings.duffel_access_token:
        return DuffelProvider(settings.duffel_access_token.get_secret_value(), httpx.Client())
    return None
