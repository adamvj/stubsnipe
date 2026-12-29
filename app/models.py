"""Pydantic schemas: stored rows, plus API requests and responses.

`Event` and `Guest` hold secrets and must never be returned from a route. The `Public...` and
`Host...` classes list exactly what each audience may see.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, available_timezones

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
)

EventStatus = Literal["pending_payment", "live", "completed", "cancelled"]
# "cancelled" is a guest who gave up their place. "removed" is one the host took off the list.
GuestStatus = Literal["confirmed", "waitlisted", "checked_in", "cancelled", "removed"]
ScanResult = Literal["valid", "already_scanned", "waitlisted", "cancelled", "removed", "invalid"]
Paper = Literal["pink", "yellow", "orange", "blue"]

EVENT_LENGTH = timedelta(hours=18)  # after this the event is over and its job is done


def iso_utc(moment: datetime | None = None) -> str:
    return (moment or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


class Account(BaseModel):
    """A host."""

    id: str
    email: str
    created_at: str


class Event(BaseModel):
    """One row of the events table. Contains the secret address."""

    id: str
    account_id: str
    slug: str
    title: str
    neighborhood: str
    secret_address: str
    entry_instructions: str | None = None
    timezone: str
    event_start_at: str
    reveal_at: str
    capacity: int
    payment_note: str | None = None
    paper: Paper = "pink"
    approval: bool = False  # the host says yes to each guest, so nobody is confirmed on their own
    status: EventStatus
    stripe_session_id: str | None = None
    door_key: str | None = None  # opens the door page, and nothing else, without signing in
    message: str | None = None
    message_at: str | None = None
    changed_at: str | None = None  # last edit made after the address went out
    revealed_at: str | None = None
    cancelled_at: str | None = None
    created_at: str

    @property
    def is_revealed(self) -> bool:
        return self.status in ("live", "completed") and self.reveal_at <= iso_utc()

    @property
    def is_over(self) -> bool:
        return datetime.fromisoformat(self.event_start_at) + EVENT_LENGTH < datetime.now(UTC)

    @property
    def doors_open(self) -> bool:
        return self.event_start_at <= iso_utc()

    @property
    def can_edit(self) -> bool:
        return self.status in ("pending_payment", "live") and not self.doors_open

    @property
    def starts(self) -> str:
        return local_label(self.event_start_at, self.timezone)

    @property
    def reveals(self) -> str:
        return local_label(self.reveal_at, self.timezone)

    @property
    def start_local(self) -> str:
        """For a datetime-local input."""
        moment = datetime.fromisoformat(self.event_start_at).astimezone(ZoneInfo(self.timezone))
        return moment.strftime("%Y-%m-%dT%H:%M")

    @property
    def reveal_hours_before(self) -> int:
        gap = datetime.fromisoformat(self.event_start_at) - datetime.fromisoformat(self.reveal_at)
        return round(gap.total_seconds() / 3600)


class Guest(BaseModel):
    """One row of the guests table. `qr_token` is the pass itself, so treat it as a password."""

    id: str
    event_id: str
    name: str
    email: str
    status: GuestStatus
    qr_token: str
    scan_id: str | None = None
    pass_requested_at: str
    pass_sent_at: str | None = None
    reveal_sent_at: str | None = None
    cancel_sent_at: str | None = None
    message_due_at: str | None = None  # set while they're owed the host's latest message
    checked_in_at: str | None = None
    created_at: str

    @property
    def is_in(self) -> bool:
        return self.status in ("confirmed", "checked_in")


class Headcount(BaseModel):
    confirmed: int = 0  # everyone with a place, including those already inside
    waitlisted: int = 0
    checked_in: int = 0


def _known_timezone(value: str) -> str:
    if value not in available_timezones():
        raise ValueError("Choose a time zone from the list.")
    return value


Line = Annotated[str, StringConstraints(min_length=1, max_length=120)]
Notes = Annotated[str, StringConstraints(max_length=500)]


class EventForm(BaseModel):
    """What a host fills in, for a new event or an edit."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: Line
    neighborhood: Line
    secret_address: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    entry_instructions: Notes | None = None
    timezone: Annotated[str, AfterValidator(_known_timezone)] = "America/Chicago"
    event_start_at: datetime  # without an offset, it's read as local time in `timezone`
    reveal_hours_before: int = Field(default=2, ge=0, le=168)
    capacity: int = Field(gt=0, le=10_000)
    payment_note: Notes | None = None
    paper: Paper = "pink"
    approval: bool = False

    @field_validator("event_start_at")
    @classmethod
    def _to_utc_in_the_future(cls, value: datetime, info: ValidationInfo) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo(info.data.get("timezone", "UTC")))
        value = value.astimezone(UTC)
        if value < datetime.now(UTC):
            raise ValueError("Doors have to open in the future.")
        return value

    def columns(self) -> dict:
        """Values for the events table."""
        fields = self.model_dump(exclude={"event_start_at", "reveal_hours_before"})
        for name in ("entry_instructions", "payment_note"):
            fields[name] = fields[name] or None
        reveal = self.event_start_at - timedelta(hours=self.reveal_hours_before)
        return fields | {
            "event_start_at": iso_utc(self.event_start_at),
            "reveal_at": iso_utc(reveal),
        }


class EmailRequest(BaseModel):
    email: EmailStr


class RsvpRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    email: EmailStr


class MessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    message: Annotated[str, StringConstraints(min_length=1, max_length=500)]


class CheckinRequest(BaseModel):
    """Either a scanned token, or a guest picked from the list by name."""

    model_config = ConfigDict(str_strip_whitespace=True)

    qr_token: str | None = None
    guest_id: str | None = None
    # Chosen by the door phone for each scan, so repeating a request can't turn it red.
    scan_id: Annotated[str, StringConstraints(max_length=64)] | None = None


class CheckinResponse(BaseModel):
    result: ScanResult
    guest_name: str | None = None
    checked_in_at: str | None = None
    checked_in: int
    confirmed: int


class NextStep(BaseModel):
    """Either somewhere to go next, or something to say."""

    redirect_url: str | None = None
    message: str | None = None


class RsvpResponse(BaseModel):
    status: Literal["confirmed", "waitlisted", "check_email"]
    message: str
    pass_url: str | None = None  # demo mode only, where no email is sent


class PublicEvent(BaseModel):
    """Everything a stranger may know. Adding a field here publishes it."""

    slug: str
    title: str
    neighborhood: str
    starts: str
    event_start_at: str
    reveal_at: str
    status: EventStatus
    capacity: int
    spots_left: int
    approval: bool


class HostEvent(BaseModel):
    id: str
    slug: str
    title: str
    neighborhood: str
    secret_address: str
    entry_instructions: str | None
    timezone: str
    event_start_at: str
    reveal_at: str
    capacity: int
    payment_note: str | None
    paper: Paper
    approval: bool
    status: EventStatus
    headcount: Headcount


class DoorGuest(BaseModel):
    """What the door phone keeps in memory so it can check passes without a signal."""

    id: str
    name: str
    status: GuestStatus
    token_hash: str  # SHA-256, so a lost phone doesn't hold usable passes
    checked_in_at: str | None


class DoorList(BaseModel):
    checked_in: int
    confirmed: int
    capacity: int
    guests: list[DoorGuest]


class JobSummary(BaseModel):
    revealed: int = 0
    sent: int = 0
    failed: int = 0


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    demo_mode: bool


def local_label(value: str, timezone: str) -> str:
    """Sat, Jan 9 at 10:00 PM CST, in the event's own time zone."""
    moment = datetime.fromisoformat(value).astimezone(ZoneInfo(timezone))
    hour = f"{moment.hour % 12 or 12}:{moment:%M} {'AM' if moment.hour < 12 else 'PM'}"
    return f"{moment:%a, %b} {moment.day} at {hour} {moment.tzname()}"
