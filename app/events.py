"""The rules of an event: RSVPs, the address reveal, the door, and every guest email."""

import logging
import re
import secrets
import threading
from datetime import UTC, datetime, timedelta

from app.db import Database, events, guests
from app.models import (
    CheckinRequest,
    CheckinResponse,
    DoorGuest,
    DoorList,
    Event,
    EventForm,
    Guest,
    JobSummary,
    PublicEvent,
    iso_utc,
)
from app.notifier import Notifier
from app.passes import token_hash

logger = logging.getLogger("stubsnipe.events")

# Resend remembers idempotency keys for 24 hours, so retrying for longer could double-send.
RETRY_WINDOW = timedelta(hours=23)
RESEND_COOLDOWN = timedelta(minutes=5)
TOLD_TO_GUESTS = ("title", "neighborhood", "event_start_at", "reveal_at", "payment_note")


class Events:
    def __init__(self, db: Database, notifier: Notifier):
        self._db = db
        self._notifier = notifier
        self._sending = threading.Lock()

    # --- before the night --------------------------------------------------

    def create(self, account_id: str, form: EventForm) -> Event:
        words = re.sub(r"[^a-z0-9]+", "-", form.title.lower()).strip("-")[:40].strip("-")
        # The random end stops anyone finding events by guessing titles.
        slug = f"{words or 'event'}-{secrets.token_hex(4)}"
        return self._db.create_event(account_id, slug, **form.columns())

    def edit(self, event: Event, form: EventForm) -> bool:
        """Change an event that hasn't been revealed yet, and tell guests if their plans change."""
        fields = form.columns()
        if not self._db.edit_event(event.id, **fields):
            return False
        if any(getattr(event, name) != fields[name] for name in TOLD_TO_GUESTS):
            self._db.tell_guests_again(event.id)
        return True

    def public_view(self, event: Event) -> PublicEvent:
        taken = self._db.headcount(event.id).confirmed
        return PublicEvent(
            **event.model_dump(include=PublicEvent.model_fields.keys() - {"starts", "spots_left"}),
            starts=event.starts,
            spots_left=max(0, event.capacity - taken),
        )

    def rsvp(self, event: Event, name: str, email: str) -> tuple[Guest, bool] | None:
        """Returns the guest and whether they're new, or None if RSVPs are closed."""
        outcome = None if event.is_over else self._db.rsvp(event.id, name, email)
        if outcome and not outcome[1]:
            self._db.request_pass_again(outcome[0].id, RESEND_COOLDOWN)
        return outcome

    # --- the job -----------------------------------------------------------

    def run(self) -> JobSummary:
        """Reveal what's due, close what's over, and send every email still owed."""
        summary = JobSummary(revealed=self._db.mark_revealed())
        self._db.complete_finished()
        self.send_due(summary)
        if summary != JobSummary():
            logger.info("Job finished: %s", summary)
        return summary

    def send_due(self, summary: JobSummary | None = None) -> JobSummary:
        summary = summary or JobSummary()
        now = iso_utc()
        cutoff = iso_utc(datetime.now(UTC) - RETRY_WINDOW)
        requested = guests.c.pass_requested_at
        live = events.c.status == "live"
        with self._sending:
            # The address, once it's time. This carries the pass too, so it replaces that email.
            for event, guest in self._db.unsent(
                "reveal_sent_at",
                live,
                events.c.reveal_at <= now,
                guests.c.status == "confirmed",
                (events.c.reveal_at > cutoff) | (requested > cutoff),
            ):
                send = self._notifier.send_reveal
                self._attempt(send, event, guest, summary, "reveal_sent_at", "pass_sent_at")
            for event, guest in self._db.unsent(
                "pass_sent_at",
                live,
                requested > cutoff,
                (events.c.reveal_at > now) | (guests.c.status == "waitlisted"),
                guests.c.status.in_(("confirmed", "waitlisted")),
            ):
                self._attempt(self._notifier.send_pass, event, guest, summary, "pass_sent_at")
            for event, guest in self._db.unsent(
                "cancel_sent_at",
                events.c.status == "cancelled",
                events.c.cancelled_at > cutoff,
                guests.c.status.in_(("confirmed", "waitlisted")),
            ):
                send = self._notifier.send_cancelled
                self._attempt(send, event, guest, summary, "cancel_sent_at")
        return summary

    def _attempt(self, send, event: Event, guest: Guest, summary: JobSummary, *sent: str) -> None:
        """One failed email never stops the rest. It stays unsent and is tried again."""
        try:
            send(event, guest)
            self._db.mark_sent(guest, *sent)
            summary.sent += 1
        except Exception:
            summary.failed += 1
            logger.exception("Email to guest %s failed; retrying next time", guest.id)

    # --- the door ----------------------------------------------------------

    def door_list(self, event: Event) -> DoorList:
        count = self._db.headcount(event.id)
        return DoorList(
            checked_in=count.checked_in,
            confirmed=count.confirmed,
            capacity=event.capacity,
            guests=[
                DoorGuest(
                    id=guest.id,
                    name=guest.name,
                    status=guest.status,
                    token_hash=token_hash(guest.qr_token),
                    checked_in_at=guest.checked_in_at,
                )
                for guest in self._db.guests_of(event.id)
            ],
        )

    def check_in(self, event: Event, request: CheckinRequest) -> CheckinResponse:
        guest = None
        if request.qr_token:
            guest = self._db.guest_by_token(request.qr_token)
        elif request.guest_id:
            guest = self._db.guest(request.guest_id)
        if guest is None or guest.event_id != event.id:
            return self._answer(event, "invalid")

        if self._db.check_in(guest.id, event.id, request.scan_id):
            return self._answer(event, "valid", guest)
        guest = self._db.guest(guest.id)  # find out why not, from the current row
        if guest.status == "checked_in":
            # The door phone resends a scan if the reply got lost. That isn't a second entry.
            repeat = request.scan_id is not None and request.scan_id == guest.scan_id
            return self._answer(event, "valid" if repeat else "already_scanned", guest)
        return self._answer(event, guest.status, guest)

    def _answer(self, event: Event, result: str, guest: Guest | None = None) -> CheckinResponse:
        guest = self._db.guest(guest.id) if guest else None
        count = self._db.headcount(event.id)
        return CheckinResponse(
            result=result,
            guest_name=guest.name if guest else None,
            checked_in_at=guest.checked_in_at if guest else None,
            checked_in=count.checked_in,
            confirmed=count.confirmed,
        )

    # --- demo --------------------------------------------------------------

    def seed_demo(self, account_id: str) -> Event:
        """A live event with one guest inside, one on the list and one waiting."""
        doors = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=30)
        form = EventForm(
            title="Afters: East Side Warehouse",
            neighborhood="East Austin",
            secret_address="1400 Example Street, Unit B, Austin, TX",
            entry_instructions="Blue door behind the taco truck. Knock twice.",
            event_start_at=doors,
            capacity=2,
            payment_note="$10 at the door, cash or Venmo.",
        )
        event = self.create(account_id, form)
        self._db.activate_event(event.id)
        for name in ("Jordan Reyes", "Maya Chen", "Sam Okafor"):  # the third one finds it full
            guest, _ = self._db.rsvp(event.id, name, f"{name.split()[0].lower()}@example.com")
            if name.startswith("Jordan"):
                self._db.check_in(guest.id, event.id, None)
        self.send_due()
        return self._db.event(event.id)
