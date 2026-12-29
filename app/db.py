"""Schema and queries. SQLAlchemy Core keeps the SQL visible and the database swappable."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    Table,
    Text,
    create_engine,
    event,
    insert,
    select,
    update,
)

from app.models import Snapshot, SnapshotStatus, Watch
from app.providers.base import PriceSnapshot

metadata = MetaData()

# Named apart from the old ticket tables, so a database from that version still opens.
watches = Table(
    "flight_watches",
    metadata,
    Column("id", Text, primary_key=True),
    Column("provider", Text, nullable=False),
    Column("origin", Text, nullable=False),
    Column("destination", Text, nullable=False),
    Column("depart_date", Text, nullable=False),
    Column("return_date", Text),
    Column("nonstop_only", Boolean, nullable=False),
    Column("include_carry_on", Boolean, nullable=False),
    Column("earliest_depart_hour", Integer),
    Column("latest_depart_hour", Integer),
    Column("max_price", Float, CheckConstraint("max_price > 0"), nullable=False),
    Column("contact_email", Text, nullable=False),
    Column("status", Text, nullable=False, index=True),
    Column("last_seen_price", Float),
    # Describes the flight behind last_seen_price. Frozen once the watch triggers.
    Column("matched_flight_summary", Text),
    Column("booking_url", Text),
    Column("last_checked_at", Text),
    Column("triggered_at", Text),
    # Set once the alert is handed off. Triggered but not notified means "retry the email".
    Column("notified_at", Text),
    Column("stripe_session_id", Text),
    Column("created_at", Text, nullable=False),
)

price_snapshots = Table(
    "flight_price_snapshots",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("watch_id", Text, ForeignKey("flight_watches.id"), nullable=False, index=True),
    Column("observed_price", Float),
    Column("observed_at", Text, nullable=False),
    Column("status", Text, nullable=False),
)


def iso_utc(moment: datetime | None = None) -> str:
    return (moment or datetime.now(UTC)).isoformat(timespec="seconds")


class Database:
    def __init__(self, url: str):
        self.engine = create_engine(url, pool_pre_ping=True)
        if self.engine.dialect.name == "sqlite":
            event.listen(self.engine, "connect", _configure_sqlite)

    def init_schema(self) -> None:
        metadata.create_all(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    # --- watches -----------------------------------------------------------

    def create_watch(self, **fields) -> Watch:
        watch = Watch(
            id=str(uuid.uuid4()), status="pending_payment", created_at=iso_utc(), **fields
        )
        with self.engine.begin() as conn:
            conn.execute(insert(watches).values(**watch.model_dump()))
        return watch

    def get_watch(self, watch_id: str) -> Watch | None:
        found = self._watches(watches.c.id == watch_id)
        return found[0] if found else None

    def active_watches(self) -> list[Watch]:
        return self._watches(watches.c.status == "active")

    def set_checkout_session(self, watch_id: str, session_id: str) -> None:
        self._update(watches.c.id == watch_id, stripe_session_id=session_id)

    # Each transition below is a single conditional UPDATE. The WHERE clause is the lock:
    # when two callers race, exactly one matches the row and gets True.

    def activate(self, watch_id: str) -> bool:
        """pending_payment -> active. A replayed webhook gets False."""
        return self._update(
            watches.c.id == watch_id, watches.c.status == "pending_payment", status="active"
        )

    def trigger(self, watch_id: str) -> bool:
        """active -> triggered, if the last matching price is within budget.

        A NULL price never satisfies `<=` in SQL, so an unknown price cannot trigger.
        """
        return self._update(
            watches.c.id == watch_id,
            watches.c.status == "active",
            watches.c.last_seen_price <= watches.c.max_price,
            status="triggered",
            triggered_at=iso_utc(),
        )

    def expire_departed(self) -> int:
        """active -> expired once the departure date has passed in every time zone."""
        cutoff = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
        query = (
            update(watches)
            .where(watches.c.status == "active", watches.c.depart_date < cutoff)
            .values(status="expired")
        )
        with self.engine.begin() as conn:
            return conn.execute(query).rowcount

    def unsent_alerts(self, max_age: timedelta) -> list[Watch]:
        return self._watches(
            watches.c.status == "triggered",
            watches.c.notified_at.is_(None),
            watches.c.triggered_at >= iso_utc(datetime.now(UTC) - max_age),
        )

    def mark_notified(self, watch_id: str) -> None:
        self._update(watches.c.id == watch_id, notified_at=iso_utc())

    # --- price history -----------------------------------------------------

    def record_check(self, watch_id: str, found: PriceSnapshot | None) -> None:
        """Append a snapshot. `None` means the search failed.

        Without a matching price, the last known match stays as it was. Only an active watch
        is updated, so a late check can't change the flight an alert was sent for.
        """
        now = iso_utc()
        price = found.lowest_price if found else None
        status: SnapshotStatus = "error"
        if found:
            status = "missing_price" if price is None else "ok"
        changes = {"last_checked_at": now}
        if price is not None:
            changes |= {
                "last_seen_price": price,
                "matched_flight_summary": found.summary,
                "booking_url": found.booking_url,
            }
        with self.engine.begin() as conn:
            conn.execute(
                insert(price_snapshots).values(
                    watch_id=watch_id, observed_price=price, observed_at=now, status=status
                )
            )
            conn.execute(
                update(watches)
                .where(watches.c.id == watch_id, watches.c.status == "active")
                .values(**changes)
            )

    def snapshots(self, watch_id: str, limit: int = 50) -> list[Snapshot]:
        """Most recent first."""
        query = (
            select(price_snapshots)
            .where(price_snapshots.c.watch_id == watch_id)
            .order_by(price_snapshots.c.id.desc())
            .limit(limit)
        )
        with self.engine.connect() as conn:
            return [Snapshot(**row) for row in conn.execute(query).mappings()]

    # --- helpers -----------------------------------------------------------

    def _watches(self, *where) -> list[Watch]:
        query = select(watches).where(*where).order_by(watches.c.created_at)
        with self.engine.connect() as conn:
            return [Watch(**row) for row in conn.execute(query).mappings()]

    def _update(self, *where, **values) -> bool:
        with self.engine.begin() as conn:
            return conn.execute(update(watches).where(*where).values(**values)).rowcount == 1


def _configure_sqlite(connection, _record) -> None:
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 10000")
