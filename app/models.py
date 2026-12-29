"""Pydantic schemas: the stored watch, plus API requests and responses."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    EmailStr,
    Field,
    ValidationInfo,
    field_validator,
)

from app.providers.base import FlightQuery, FlightRules

ProviderName = Literal["mock", "duffel"]
WatchStatus = Literal["pending_payment", "active", "triggered", "expired", "cancelled"]
SnapshotStatus = Literal["ok", "error", "missing_price"]

AirportCode = Annotated[
    str,
    BeforeValidator(lambda value: value.strip().upper() if isinstance(value, str) else value),
    Field(pattern=r"^[A-Z]{3}$"),
]
Hour = Annotated[int, Field(ge=0, le=23)]

BOOKING_WINDOW = timedelta(days=330)  # airlines publish schedules about this far ahead


class Watch(BaseModel):
    """One row of the watches table."""

    id: str
    provider: ProviderName
    origin: str
    destination: str
    depart_date: str
    return_date: str | None = None
    nonstop_only: bool = False
    include_carry_on: bool = False
    earliest_depart_hour: int | None = None
    latest_depart_hour: int | None = None
    max_price: float
    contact_email: str
    status: WatchStatus
    last_seen_price: float | None = None  # lowest price that fit the rules, never zero
    matched_flight_summary: str | None = None
    booking_url: str | None = None
    last_checked_at: str | None = None
    triggered_at: str | None = None
    notified_at: str | None = None
    stripe_session_id: str | None = None
    created_at: str

    @property
    def query(self) -> FlightQuery:
        return FlightQuery(self.origin, self.destination, self.depart_date, self.return_date)

    @property
    def rules(self) -> FlightRules:
        return FlightRules(
            self.nonstop_only,
            self.include_carry_on,
            self.earliest_depart_hour,
            self.latest_depart_hour,
        )

    @property
    def route(self) -> str:
        return f"{self.origin} to {self.destination}"

    @property
    def dates(self) -> str:
        return trip_dates(self.query)

    @property
    def masked_email(self) -> str:
        name, _, domain = self.contact_email.partition("@")
        return f"{name[:1]}***@{domain}"


class Snapshot(BaseModel):
    observed_price: float | None
    observed_at: str
    status: SnapshotStatus


class WatchCreate(BaseModel):
    origin: AirportCode
    destination: AirportCode
    depart_date: date
    return_date: date | None = None
    nonstop_only: bool = False
    include_carry_on: bool = False
    earliest_depart_hour: Hour | None = None
    latest_depart_hour: Hour | None = None
    max_price: float = Field(gt=0, le=100_000, allow_inf_nan=False)
    contact_email: EmailStr

    @field_validator("destination")
    @classmethod
    def _different_airports(cls, value: str, info: ValidationInfo) -> str:
        if value == info.data.get("origin"):
            raise ValueError("Choose two different airports.")
        return value

    @field_validator("depart_date")
    @classmethod
    def _bookable_date(cls, value: date) -> date:
        # A day of slack: it can still be yesterday where the customer is.
        today = datetime.now(UTC).date()
        if value < today - timedelta(days=1):
            raise ValueError("The departure date has passed.")
        if value > today + BOOKING_WINDOW:
            raise ValueError("Airlines don't sell flights that far ahead yet.")
        return value

    @field_validator("return_date")
    @classmethod
    def _return_after_departure(cls, value: date | None, info: ValidationInfo) -> date | None:
        depart = info.data.get("depart_date")
        if value and depart and value < depart:
            raise ValueError("The return date is before the departure date.")
        return value

    @field_validator("latest_depart_hour")
    @classmethod
    def _window_in_order(cls, value: int | None, info: ValidationInfo) -> int | None:
        earliest = info.data.get("earliest_depart_hour")
        if value is not None and earliest is not None and value <= earliest:
            raise ValueError("The latest departure must be after the earliest.")
        return value

    @property
    def query(self) -> FlightQuery:
        return FlightQuery(
            self.origin,
            self.destination,
            self.depart_date.isoformat(),
            self.return_date.isoformat() if self.return_date else None,
        )


class CheckoutResponse(BaseModel):
    watch_id: str
    checkout_url: str


class WatchDetail(BaseModel):
    """Public view of a watch. Leaves out the Stripe session and masks the email."""

    id: str
    provider: ProviderName
    origin: str
    destination: str
    depart_date: str
    return_date: str | None
    nonstop_only: bool
    include_carry_on: bool
    earliest_depart_hour: int | None
    latest_depart_hour: int | None
    max_price: float
    contact_email: str
    status: WatchStatus
    last_seen_price: float | None
    matched_flight_summary: str | None
    booking_url: str | None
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


def trip_dates(query: FlightQuery) -> str:
    """Mar 3 to Mar 8, or Mar 3 (one way)."""

    def label(day: str) -> str:
        parsed = date.fromisoformat(day)
        return f"{parsed:%b} {parsed.day}"

    if query.return_date:
        return f"{label(query.depart_date)} to {label(query.return_date)}"
    return f"{label(query.depart_date)} (one way)"
