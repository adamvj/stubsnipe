"""Schema and queries. SQLAlchemy Core keeps the SQL visible and the database swappable."""

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    DDL,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    case,
    create_engine,
    delete,
    event,
    false,
    func,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateColumn

from app.models import (
    EVENT_LENGTH,
    Account,
    Event,
    Guest,
    GuestStatus,
    Headcount,
    iso_utc,
)

HAS_A_PLACE = ("confirmed", "checked_in")

metadata = MetaData()

accounts = Table(
    "accounts",
    metadata,
    Column("id", Text, primary_key=True),
    Column("email", Text, nullable=False, unique=True),
    Column("created_at", Text, nullable=False),
)

# Browser sessions and emailed sign-in links. Only a hash of each token is stored.
tokens = Table(
    "host_tokens",
    metadata,
    Column("token_hash", Text, primary_key=True),
    Column("kind", Text, nullable=False),  # "session" or "link"
    Column("account_id", Text, ForeignKey("accounts.id"), nullable=False, index=True),
    Column("created_at", Text, nullable=False),
    Column("expires_at", Text, nullable=False),
)

events = Table(
    "events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("account_id", Text, ForeignKey("accounts.id"), nullable=False, index=True),
    Column("slug", Text, nullable=False, unique=True),
    Column("title", Text, nullable=False),
    Column("neighborhood", Text, nullable=False),
    Column("secret_address", Text, nullable=False),
    Column("entry_instructions", Text),
    Column("timezone", Text, nullable=False),
    Column("event_start_at", Text, nullable=False),
    Column("reveal_at", Text, nullable=False),
    Column("capacity", Integer, CheckConstraint("capacity > 0"), nullable=False),
    Column("payment_note", Text),
    Column("paper", Text, nullable=False),
    Column("approval", Boolean, nullable=False, server_default=false()),
    Column("status", Text, nullable=False, index=True),
    Column("stripe_session_id", Text),
    Column("door_key", Text, index=True),
    Column("message", Text),
    Column("message_at", Text),
    Column("changed_at", Text),
    Column("erased_at", Text),  # when guests' names and emails were deleted
    Column("revealed_at", Text),
    Column("cancelled_at", Text),
    Column("created_at", Text, nullable=False),
)

guests = Table(
    "guests",
    metadata,
    Column("id", Text, primary_key=True),
    Column("event_id", Text, ForeignKey("events.id"), nullable=False, index=True),
    Column("name", Text, nullable=False),
    Column("email", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("qr_token", Text, nullable=False, unique=True),
    Column("scan_id", Text),  # which scan let them in, so repeating it isn't a second entry
    # Each email has its own "sent" column, set only after a send succeeds.
    Column("pass_requested_at", Text, nullable=False),
    Column("pass_sent_at", Text),
    Column("reveal_sent_at", Text),
    Column("cancel_sent_at", Text),
    Column("message_due_at", Text),  # the other way round: empty once the message is sent
    Column("checked_in_at", Text),
    Column("created_at", Text, nullable=False),
    UniqueConstraint("event_id", "email"),
)


class Database:
    def __init__(self, url: str):
        self.engine = create_engine(url, pool_pre_ping=True)
        if self.engine.dialect.name == "sqlite":
            event.listen(self.engine, "connect", _configure_sqlite)

    def init_schema(self) -> None:
        metadata.create_all(self.engine)
        self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Bring an older database up to date. New columns must be nullable or have a default."""
        existing = inspect(self.engine)
        for table in metadata.sorted_tables:
            present = {column["name"] for column in existing.get_columns(table.name)}
            for column in table.columns:
                if column.name not in present:
                    ddl = CreateColumn(column).compile(self.engine)
                    with self.engine.begin() as conn:
                        conn.execute(DDL(f"ALTER TABLE {table.name} ADD COLUMN {ddl}"))

    def close(self) -> None:
        self.engine.dispose()

    # --- hosts -------------------------------------------------------------

    def get_or_create_account(self, email: str) -> Account:
        email = email.lower()
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    insert(accounts).values(id=str(uuid.uuid4()), email=email, created_at=iso_utc())
                )
        except IntegrityError:
            pass  # already there
        return self._account(accounts.c.email == email)

    def account(self, account_id: str) -> Account | None:
        return self._account(accounts.c.id == account_id)

    # --- access tokens -----------------------------------------------------

    def add_token(self, token_hash: str, kind: str, account_id: str, lifetime: timedelta) -> None:
        now = datetime.now(UTC)
        with self.engine.begin() as conn:
            conn.execute(delete(tokens).where(tokens.c.expires_at < iso_utc(now)))
            conn.execute(
                insert(tokens).values(
                    token_hash=token_hash,
                    kind=kind,
                    account_id=account_id,
                    created_at=iso_utc(now),
                    expires_at=iso_utc(now + lifetime),
                )
            )

    def token_owner(self, token_hash: str, kind: str) -> str | None:
        query = select(tokens.c.account_id).where(
            tokens.c.token_hash == token_hash,
            tokens.c.kind == kind,
            tokens.c.expires_at > iso_utc(),
        )
        with self.engine.connect() as conn:
            return conn.execute(query).scalar()

    def delete_token(self, token_hash: str) -> bool:
        """True for exactly one caller, which is what makes a sign-in link single use."""
        with self.engine.begin() as conn:
            result = conn.execute(delete(tokens).where(tokens.c.token_hash == token_hash))
            return result.rowcount == 1

    def recent_link(self, account_id: str, within: timedelta) -> bool:
        query = select(func.count()).where(
            tokens.c.account_id == account_id,
            tokens.c.kind == "link",
            tokens.c.created_at > iso_utc(datetime.now(UTC) - within),
        )
        with self.engine.connect() as conn:
            return conn.execute(query).scalar() > 0

    # --- events ------------------------------------------------------------

    def create_event(self, account_id: str, slug: str, **fields) -> Event:
        new = Event(
            id=str(uuid.uuid4()),
            account_id=account_id,
            slug=slug,
            status="pending_payment",
            created_at=iso_utc(),
            **fields,
        )
        with self.engine.begin() as conn:
            conn.execute(insert(events).values(**new.model_dump()))
        return new

    def event(self, event_id: str) -> Event | None:
        found = self._events(events.c.id == event_id)
        return found[0] if found else None

    def event_by_slug(self, slug: str) -> Event | None:
        found = self._events(events.c.slug == slug)
        return found[0] if found else None

    def events_of(self, account_id: str) -> list[Event]:
        return self._events(events.c.account_id == account_id)

    def edit_event(self, event_id: str, *, revealed: bool, notify: bool, **fields) -> bool:
        """Save changes, and queue an email to confirmed guests if `notify`.

        `revealed` is what the caller based the edit on. If the reveal happened meanwhile,
        nothing is saved, or an edit could take back an address that has already gone out.
        """
        now = iso_utc()
        if revealed:
            fields = {name: value for name, value in fields.items() if name != "reveal_at"}
            fields["changed_at"] = now
        with self.engine.begin() as conn:
            saved = conn.execute(
                update(events)
                .where(
                    events.c.id == event_id,
                    events.c.status.in_(("pending_payment", "live")),
                    events.c.event_start_at > now,
                    events.c.reveal_at <= now if revealed else events.c.reveal_at > now,
                )
                .values(**fields)
            )
            if saved.rowcount and notify:
                conn.execute(
                    update(guests)
                    .where(guests.c.event_id == event_id, guests.c.status == "confirmed")
                    .values(pass_requested_at=now, pass_sent_at=None, reveal_sent_at=None)
                )
            return saved.rowcount == 1

    def set_door_key(self, event_id: str, key: str | None) -> bool:
        return self._update(
            events, events.c.id == event_id, events.c.status == "live", door_key=key
        )

    def event_by_door_key(self, key: str) -> Event | None:
        found = self._events(events.c.door_key == key)
        return found[0] if found else None

    def post_message(self, event_id: str, message: str, cooldown: timedelta) -> bool:
        """Save the host's message and queue it for everyone who has a place right now."""
        now = datetime.now(UTC)
        with self.engine.begin() as conn:
            posted = conn.execute(
                update(events)
                .where(
                    events.c.id == event_id,
                    events.c.status == "live",
                    events.c.message_at.is_(None) | (events.c.message_at < iso_utc(now - cooldown)),
                )
                .values(message=message, message_at=iso_utc(now))
            )
            if posted.rowcount:
                conn.execute(
                    update(guests)
                    .where(guests.c.event_id == event_id, guests.c.status.in_(HAS_A_PLACE))
                    .values(message_due_at=iso_utc(now))
                )
            return posted.rowcount == 1

    def erase_old_guests(self, older_than: timedelta) -> int:
        """Delete guests' names, emails and passes from past events, keeping the headcount."""
        with self.engine.begin() as conn:
            done = conn.execute(
                update(events)
                .where(
                    events.c.status.in_(("completed", "cancelled")),
                    events.c.event_start_at < iso_utc(datetime.now(UTC) - older_than),
                    events.c.erased_at.is_(None),
                )
                .values(erased_at=iso_utc())
                .returning(events.c.id)
            )
            ids = [row.id for row in done]
            if ids:
                conn.execute(
                    update(guests)
                    .where(guests.c.event_id.in_(ids))
                    .values(
                        name="Deleted guest",
                        email=guests.c.id + "@erased.invalid",
                        qr_token="erased-" + guests.c.id,
                    )
                )
            return len(ids)

    def set_checkout(self, event_id: str, session_id: str) -> None:
        self._update(events, events.c.id == event_id, stripe_session_id=session_id)

    def activate_event(self, event_id: str) -> bool:
        """pending_payment -> live. A replayed webhook changes nothing."""
        return self._update(
            events,
            events.c.id == event_id,
            events.c.status == "pending_payment",
            status="live",
        )

    def cancel_event(self, event_id: str) -> bool:
        return self._update(
            events,
            events.c.id == event_id,
            events.c.status.in_(("pending_payment", "live")),
            status="cancelled",
            cancelled_at=iso_utc(),
        )

    def reveal_now(self, event_id: str) -> bool:
        return self._update(
            events,
            events.c.id == event_id,
            events.c.status == "live",
            events.c.reveal_at > iso_utc(),
            reveal_at=iso_utc(),
        )

    def mark_revealed(self) -> int:
        """Note every live event whose reveal time has come. Returns how many are new."""
        now = iso_utc()
        return self._update_many(
            events,
            events.c.status == "live",
            events.c.reveal_at <= now,
            events.c.revealed_at.is_(None),
            revealed_at=now,
        )

    def complete_finished(self) -> int:
        return self._update_many(
            events,
            events.c.status == "live",
            events.c.event_start_at < iso_utc(datetime.now(UTC) - EVENT_LENGTH),
            status="completed",
        )

    # --- guests ------------------------------------------------------------

    def rsvp(self, event_id: str, name: str, email: str) -> tuple[Guest, bool] | None:
        """Give out a place, or a spot on the waitlist. Returns the guest and whether it's new.

        None means the event isn't taking RSVPs. The first statement writes to the event's row,
        which makes simultaneous RSVPs for one event take turns, so the count that follows is
        still true when the guest is added.
        """
        email = email.lower()
        with self.engine.begin() as conn:
            open_event = conn.execute(
                update(events)
                .where(events.c.id == event_id, events.c.status == "live")
                .values(status="live")
            )
            if open_event.rowcount != 1:
                return None
            query = select(guests).where(guests.c.event_id == event_id, guests.c.email == email)
            existing = conn.execute(query).mappings().first()
            if existing and existing["status"] != "cancelled":
                return Guest(**existing), False

            taken = select(func.count()).where(
                guests.c.event_id == event_id, guests.c.status.in_(HAS_A_PLACE)
            )
            rules = select(events.c.capacity, events.c.approval).where(events.c.id == event_id)
            capacity, approval = conn.execute(rules).one()
            has_room = not approval and conn.execute(taken).scalar() < capacity
            now = iso_utc()
            guest = Guest(
                id=existing["id"] if existing else str(uuid.uuid4()),
                event_id=event_id,
                name=name,
                email=email,
                status="confirmed" if has_room else "waitlisted",
                qr_token=secrets.token_urlsafe(16),
                pass_requested_at=now,
                created_at=now,
            )
            if existing:  # they cancelled earlier and changed their mind
                conn.execute(delete(guests).where(guests.c.id == guest.id))
            conn.execute(insert(guests).values(**guest.model_dump()))
            return guest, True

    def request_pass_again(self, guest_id: str, cooldown: timedelta) -> bool:
        """Queue the guest's email again, unless they asked very recently."""
        return self._update(
            guests,
            guests.c.id == guest_id,
            guests.c.pass_requested_at < iso_utc(datetime.now(UTC) - cooldown),
            pass_requested_at=iso_utc(),
            pass_sent_at=None,
            reveal_sent_at=None,
        )

    def guest(self, guest_id: str) -> Guest | None:
        return self._guest(guests.c.id == guest_id)

    def guest_by_token(self, qr_token: str) -> Guest | None:
        return self._guest(guests.c.qr_token == qr_token)

    def guests_of(self, event_id: str) -> list[Guest]:
        query = select(guests).where(guests.c.event_id == event_id).order_by(guests.c.created_at)
        with self.engine.connect() as conn:
            return [Guest(**row) for row in conn.execute(query).mappings()]

    def headcount(self, event_id: str) -> Headcount:
        def count(*statuses: GuestStatus):
            return func.coalesce(func.sum(case((guests.c.status.in_(statuses), 1), else_=0)), 0)

        query = select(
            count(*HAS_A_PLACE).label("confirmed"),
            count("waitlisted").label("waitlisted"),
            count("checked_in").label("checked_in"),
        ).where(guests.c.event_id == event_id)
        with self.engine.connect() as conn:
            return Headcount(**conn.execute(query).mappings().one())

    def cancel_guest(self, guest_id: str) -> bool:
        return self._update(
            guests,
            guests.c.id == guest_id,
            guests.c.status.in_(("confirmed", "waitlisted")),
            status="cancelled",
        )

    def remove_guest(self, event_id: str, guest_id: str) -> bool:
        return self._update(
            guests,
            guests.c.id == guest_id,
            guests.c.event_id == event_id,
            guests.c.status.in_(("confirmed", "waitlisted")),
            status="removed",
        )

    def admit(self, event_id: str, guest_id: str) -> bool:
        """waitlisted -> confirmed, and queue their pass."""
        return self._update(
            guests,
            guests.c.id == guest_id,
            guests.c.event_id == event_id,
            guests.c.status == "waitlisted",
            status="confirmed",
            pass_requested_at=iso_utc(),
            pass_sent_at=None,
        )

    def promote_next(self, event_id: str) -> Guest | None:
        """Move whoever has waited longest to confirmed, and queue their pass."""
        while True:
            query = (
                select(guests.c.id)
                .where(guests.c.event_id == event_id, guests.c.status == "waitlisted")
                .order_by(guests.c.created_at)
                .limit(1)
            )
            with self.engine.connect() as conn:
                guest_id = conn.execute(query).scalar()
            if guest_id is None:
                return None
            if self.admit(
                event_id, guest_id
            ):  # otherwise someone else took this one, so try the next
                return self.guest(guest_id)

    def check_in(self, guest_id: str, event_id: str, scan_id: str | None) -> bool:
        """confirmed -> checked_in, once.

        A single conditional UPDATE, so if two phones scan one pass at the same moment, exactly
        one of them gets True.
        """
        return self._update(
            guests,
            guests.c.id == guest_id,
            guests.c.event_id == event_id,
            guests.c.status == "confirmed",
            status="checked_in",
            checked_in_at=iso_utc(),
            scan_id=scan_id,
        )

    # --- email queue -------------------------------------------------------

    def owed(self, *where) -> list[tuple[Event, Guest]]:
        """Guests owed an email, with their events."""
        query = select(guests).join(events).where(*where)
        with self.engine.connect() as conn:
            waiting = [Guest(**row) for row in conn.execute(query).mappings()]
        cache = {event_id: self.event(event_id) for event_id in {g.event_id for g in waiting}}
        return [(cache[guest.event_id], guest) for guest in waiting]

    def mark_sent(self, guest: Guest, *columns: str) -> None:
        """Tied to the request that was sent, in case another was made meanwhile."""
        self._update(
            guests,
            guests.c.id == guest.id,
            guests.c.pass_requested_at == guest.pass_requested_at,
            **{column: iso_utc() for column in columns},
        )

    def mark_message_sent(self, guest: Guest) -> None:
        self._update(
            guests,
            guests.c.id == guest.id,
            guests.c.message_due_at == guest.message_due_at,
            message_due_at=None,
        )

    # --- helpers -----------------------------------------------------------

    def _account(self, where) -> Account | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(accounts).where(where)).mappings().first()
        return Account(**row) if row else None

    def _guest(self, where) -> Guest | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(guests).where(where)).mappings().first()
        return Guest(**row) if row else None

    def _events(self, *where) -> list[Event]:
        query = select(events).where(*where).order_by(events.c.event_start_at.desc())
        with self.engine.connect() as conn:
            return [Event(**row) for row in conn.execute(query).mappings()]

    def _update(self, table: Table, *where, **values) -> bool:
        return self._update_many(table, *where, **values) == 1

    def _update_many(self, table: Table, *where, **values) -> int:
        with self.engine.begin() as conn:
            return conn.execute(update(table).where(*where).values(**values)).rowcount


def _configure_sqlite(connection, _record) -> None:
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 10000")
