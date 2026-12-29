"""Pydantic schemas: the stored watch, plus API requests and responses."""

from typing import Literal

from pydantic import BaseModel, EmailStr, Field, HttpUrl

ProviderName = Literal["mock", "seatgeek", "ticketmaster"]
WatchStatus = Literal["pending_payment", "active", "triggered", "cancelled"]
SnapshotStatus = Literal["ok", "error", "missing_price"]


class Watch(BaseModel):
    """One row of the `watches` table."""

    id: str
    event_provider: ProviderName
    event_external_id: str
    event_name: str
    event_url: str
    venue: str | None = None
    target_price: float
    contact_email: str
    status: WatchStatus
    last_seen_price: float | None = None  # None means "unknown", never zero
    last_checked_at: str | None = None
    triggered_at: str | None = None
    notified_at: str | None = None
    stripe_session_id: str | None = None
    created_at: str

    @property
    def masked_email(self) -> str:
        name, _, domain = self.contact_email.partition("@")
        return f"{name[:1]}***@{domain}"


class Snapshot(BaseModel):
    observed_price: float | None
    observed_at: str
    status: SnapshotStatus


class WatchCreate(BaseModel):
    event_url: HttpUrl
    target_price: float = Field(gt=0, le=100_000, allow_inf_nan=False)
    contact_email: EmailStr


class CheckoutResponse(BaseModel):
    watch_id: str
    checkout_url: str


class WatchDetail(BaseModel):
    """Public view of a watch. Leaves out the Stripe session and masks the email."""

    id: str
    event_provider: ProviderName
    event_name: str
    event_url: str
    venue: str | None
    target_price: float
    contact_email: str
    status: WatchStatus
    last_seen_price: float | None
    last_checked_at: str | None
    triggered_at: str | None
    created_at: str
    price_snapshots: list[Snapshot]


class PollSummary(BaseModel):
    checked: int = 0
    triggered: int = 0
    errors: int = 0


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    demo_mode: bool
