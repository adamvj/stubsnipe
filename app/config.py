"""Settings loaded from the environment (or .env), plus logging that never prints a secret."""

import logging

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    app_name: str = "StubSnipe"  # shown on every page and email
    demo_mode: bool = True
    database_url: str = "sqlite:///./stubsnipe.db"
    # Public origin of this deployment. Used in Stripe redirects and emails.
    app_base_url: str = "http://localhost:8080"

    enable_scheduler: bool = True
    # How often reveals are checked and emails are sent or retried.
    job_interval_seconds: int = Field(default=60, ge=5)
    # The price shown on the site. Checkout refuses to start if STRIPE_PRICE_ID disagrees.
    event_price_cents: int = Field(default=1900, ge=50)

    # Required by POST /api/admin/run-now outside demo mode.
    admin_token: SecretStr | None = None

    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None
    stripe_price_id: str | None = None

    resend_api_key: SecretStr | None = None
    # Resend's shared test sender. It only delivers to your own Resend account address.
    resend_from: str = "StubSnipe <onboarding@resend.dev>"

    @property
    def base_url(self) -> str:
        return self.app_base_url.rstrip("/")

    @property
    def simulated_billing(self) -> bool:
        """Fake the payment step only in demo mode, and only when Stripe isn't configured."""
        return self.demo_mode and self.stripe_secret_key is None

    @model_validator(mode="after")
    def refuse_to_charge_without_delivering(self) -> "Settings":
        """Fail at startup rather than take real money for passes that can't be sent."""
        key = self.stripe_secret_key.get_secret_value() if self.stripe_secret_key else ""
        if not key.startswith(("sk_live_", "rk_live_")):
            return self
        if self.demo_mode:
            raise ValueError(
                "DEMO_MODE=true only logs emails; do not combine it with a live Stripe key"
            )
        if not (self.stripe_webhook_secret and self.stripe_price_id and self.resend_api_key):
            raise ValueError(
                "A live Stripe key also needs STRIPE_WEBHOOK_SECRET, STRIPE_PRICE_ID "
                "and RESEND_API_KEY"
            )
        return self


class RedactingFormatter(logging.Formatter):
    """Strips known secrets from the finished log line, tracebacks included."""

    def __init__(self, fmt: str, secrets: list[str]):
        super().__init__(fmt)
        self._secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        for secret in self._secrets:
            line = line.replace(secret, "[redacted]")
        return line


def configure_logging(settings: Settings) -> None:
    secrets = [
        value.get_secret_value()
        for value in (getattr(settings, name) for name in Settings.model_fields)
        if isinstance(value, SecretStr)
    ]
    handler = logging.StreamHandler()
    handler.setFormatter(
        RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s", secrets)
    )
    logger = logging.getLogger("stubsnipe")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
