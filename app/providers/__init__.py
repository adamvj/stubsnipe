"""Provider registry: the only place that knows which ticket sources exist."""

import httpx

from app.config import Settings
from app.providers.base import EventProvider, ProviderError
from app.providers.mock import MockProvider
from app.providers.seatgeek import SeatGeekProvider
from app.providers.ticketmaster import TicketmasterProvider


class ProviderRegistry:
    def __init__(self, providers: list[EventProvider]):
        self._providers = {provider.name: provider for provider in providers}

    @property
    def mock(self) -> MockProvider | None:
        provider = self._providers.get("mock")
        return provider if isinstance(provider, MockProvider) else None

    def get(self, name: str) -> EventProvider:
        try:
            return self._providers[name]
        except KeyError:
            raise ProviderError(f"Provider '{name}' is not configured") from None

    def resolve(self, url: str) -> tuple[EventProvider, str] | None:
        """Find the provider that recognises this URL, and its event id.

        The URL is only parsed, never fetched, so user input can't steer outbound requests.
        """
        for provider in self._providers.values():
            if event_id := provider.parse_url(url):
                return provider, event_id
        return None


def build_registry(settings: Settings) -> ProviderRegistry:
    """Enable the mock in demo mode, and each real provider whose key is set."""
    client = httpx.Client(timeout=10)
    providers: list[EventProvider] = []
    if settings.demo_mode:
        providers.append(MockProvider())
    if settings.seatgeek_client_id:
        providers.append(SeatGeekProvider(settings.seatgeek_client_id.get_secret_value(), client))
    if settings.ticketmaster_api_key:
        providers.append(
            TicketmasterProvider(settings.ticketmaster_api_key.get_secret_value(), client)
        )
    return ProviderRegistry(providers)
