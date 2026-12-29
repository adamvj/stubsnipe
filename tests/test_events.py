"""The rules of the night: places, the reveal, emails and the door."""

import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

from app.config import RedactingFormatter, Settings
from app.db import Database, events, guests
from app.events import Events
from app.models import CheckinRequest, EventForm, iso_utc
from app.notifier import Notifier

ADDRESS = "1400 Hidden Street"


class FakeNotifier:
    """Records every email. Set `failing` to a guest's email to make theirs bounce."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.failing: str | None = None

    def _send(self, kind, guest):
        if self.failing in (guest.email, "everyone"):
            raise RuntimeError("email service down")
        self.sent.append((kind, guest.email))

    def send_pass(self, event, guest):
        self._send(f"pass:{guest.status}", guest)

    def send_reveal(self, event, guest):
        self._send("reveal", guest)

    def send_message(self, event, guest):
        self._send(f"message:{event.message}", guest)

    def send_cancelled(self, event, guest):
        self._send("cancelled", guest)


@pytest.fixture
def db(tmp_path):
    database = Database(f"sqlite:///{tmp_path}/test.db")
    database.init_schema()
    yield database
    database.close()


@pytest.fixture
def notifier():
    return FakeNotifier()


@pytest.fixture
def night(db, notifier):
    return Events(db, notifier)


def form(**fields):
    return EventForm(
        **{
            "title": "Low Ceiling",
            "neighborhood": "East Austin",
            "secret_address": ADDRESS,
            "event_start_at": datetime.now(UTC) + timedelta(days=1),
            "capacity": 2,
            **fields,
        }
    )


def make_event(db, night, live=True, **fields):
    event = night.create(db.get_or_create_account("host@example.com").id, form(**fields))
    if live:
        db.activate_event(event.id)
    return db.event(event.id)


def rsvp(night, event, name):
    guest, is_new = night.rsvp(event, name, f"{name}@example.com")
    return guest


def move(db, event, **times):
    """Shift an event in time, which nothing in the app allows after the fact."""
    changes = {name: iso_utc(datetime.now(UTC) + delta) for name, delta in times.items()}
    db._update(events, events.c.id == event.id, **changes)
    return db.event(event.id)


def scan(night, event, guest, scan_id=None):
    return night.check_in(event, CheckinRequest(qr_token=guest.qr_token, scan_id=scan_id))


# --- places ----------------------------------------------------------------


def test_the_guest_after_capacity_is_waitlisted(db, night):
    event = make_event(db, night, capacity=2)
    assert [rsvp(night, event, name).status for name in "abc"] == [
        "confirmed",
        "confirmed",
        "waitlisted",
    ]


def test_capacity_holds_when_everyone_arrives_at_once(db, night):
    event = make_event(db, night, capacity=5)
    barrier = threading.Barrier(20)
    results = []

    def attempt(i):
        barrier.wait()
        results.append(rsvp(night, event, f"guest{i}").status)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (results.count("confirmed"), results.count("waitlisted")) == (5, 15)
    assert db.headcount(event.id).confirmed == 5


def test_someone_inside_still_takes_up_a_place(db, night):
    event = make_event(db, night, capacity=1)
    scan(night, event, rsvp(night, event, "a"))
    assert rsvp(night, event, "b").status == "waitlisted"


def test_the_same_email_gets_one_place(db, night):
    event = make_event(db, night)
    first, is_new = night.rsvp(event, "Ana", "ana@example.com")
    again, still_new = night.rsvp(event, "Someone Else", "ANA@example.com")
    assert (is_new, still_new) == (True, False)
    assert (again.id, again.name) == (first.id, "Ana")


def test_a_cancelled_guest_frees_a_place_and_can_return_with_a_new_pass(db, night):
    event = make_event(db, night, capacity=1)
    first = rsvp(night, event, "a")
    assert db.cancel_guest(first.id)
    assert rsvp(night, event, "b").status == "confirmed"
    back = rsvp(night, event, "a")
    assert back.status == "waitlisted"
    assert back.qr_token != first.qr_token
    assert scan(night, event, first).result == "invalid"


@pytest.mark.parametrize("state", ["unpaid", "cancelled", "over"])
def test_closed_events_take_no_rsvps(db, night, state):
    event = make_event(db, night, live=state != "unpaid")
    if state == "cancelled":
        db.cancel_event(event.id)
    if state == "over":
        event = move(db, event, event_start_at=timedelta(days=-2))
    assert night.rsvp(event, "a", "a@example.com") is None


def test_promotion_takes_whoever_waited_longest(db, night, notifier):
    event = make_event(db, night, capacity=1)
    for name in "abc":
        rsvp(night, event, name)
    night.run()
    assert db.promote_next(event.id).email == "b@example.com"
    assert [g.status for g in db.guests_of(event.id)] == ["confirmed", "confirmed", "waitlisted"]
    night.run()
    assert notifier.sent[-1] == ("pass:confirmed", "b@example.com")
    assert db.promote_next(event.id).email == "c@example.com"
    assert db.promote_next(event.id) is None


# --- the reveal ------------------------------------------------------------


def test_the_address_goes_out_once_to_each_confirmed_guest(db, night, notifier):
    event = make_event(db, night, capacity=2)
    for name in "abc":
        rsvp(night, event, name)
    night.run()
    assert "reveal" not in [kind for kind, _ in notifier.sent]

    move(db, event, reveal_at=timedelta(seconds=-1))
    notifier.sent.clear()
    assert night.run().revealed == 1
    night.run()
    night.run()
    assert notifier.sent == [("reveal", "a@example.com"), ("reveal", "b@example.com")]
    assert db.event(event.id).revealed_at is not None


def test_a_failed_reveal_is_retried_without_repeating_the_others(db, night, notifier):
    event = make_event(db, night)
    for name in "ab":
        rsvp(night, event, name)
    move(db, event, reveal_at=timedelta(seconds=-1))
    notifier.failing = "a@example.com"
    assert (night.run().sent, night.run().sent) == (1, 0)
    notifier.failing = None
    assert night.run().sent == 1
    assert sorted(notifier.sent) == [("reveal", "a@example.com"), ("reveal", "b@example.com")]


def test_people_who_join_late_get_the_address_right_away(db, night, notifier):
    event = make_event(db, night, capacity=1)
    move(db, event, reveal_at=timedelta(seconds=-1))
    event = db.event(event.id)
    rsvp(night, event, "a")
    rsvp(night, event, "b")
    night.run()
    assert notifier.sent == [("reveal", "a@example.com"), ("pass:waitlisted", "b@example.com")]
    db.promote_next(event.id)
    night.run()
    assert notifier.sent[-1] == ("reveal", "b@example.com")


def test_asking_again_resends_but_not_straight_away(db, night, notifier):
    event = make_event(db, night)
    guest = rsvp(night, event, "a")
    night.run()
    rsvp(night, event, "a")
    night.run()
    assert len(notifier.sent) == 1  # asked again within minutes
    db.request_pass_again(guest.id, timedelta(0))
    night.run()
    assert len(notifier.sent) == 2


def test_cancelling_tells_everyone_once_and_stops_the_reveal(db, night, notifier):
    event = make_event(db, night, capacity=1)
    for name in "ab":
        rsvp(night, event, name)
    night.run()
    notifier.sent.clear()
    assert db.cancel_event(event.id)
    move(db, event, reveal_at=timedelta(seconds=-1))
    night.run()
    night.run()
    assert notifier.sent == [("cancelled", "a@example.com"), ("cancelled", "b@example.com")]


def test_edits_reach_guests_only_when_their_plans_change(db, night, notifier):
    start = datetime.now(UTC) + timedelta(days=1)
    event = make_event(db, night, event_start_at=start)
    rsvp(night, event, "a")
    night.run()
    notifier.sent.clear()

    assert night.edit(event, form(event_start_at=start, secret_address="Fixed typo", capacity=9))
    night.run()
    assert notifier.sent == []
    assert db.event(event.id).secret_address == "Fixed typo"

    assert night.edit(db.event(event.id), form(event_start_at=start + timedelta(hours=1)))
    night.run()
    assert notifier.sent == [("pass:confirmed", "a@example.com")]


def test_a_new_venue_after_the_reveal_reaches_everyone_who_had_the_old_one(db, night, notifier):
    start = datetime.now(UTC) + timedelta(hours=1)
    event = make_event(db, night, event_start_at=start, reveal_hours_before=0, capacity=2)
    for name in "abc":
        rsvp(night, event, name)
    scan(night, event, db.guests_of(event.id)[1])
    event = move(db, event, reveal_at=timedelta(seconds=-1))
    night.run()
    notifier.sent.clear()

    same = {"event_start_at": start, "reveal_hours_before": 0, "capacity": 2}
    assert night.edit(event, form(**same, paper="blue"))
    night.run()
    assert notifier.sent == []

    assert night.edit(db.event(event.id), form(**same, secret_address="Elsewhere"))
    night.run()
    night.run()
    assert notifier.sent == [("reveal", "a@example.com")]  # b is inside, c is still waiting
    assert db.event(event.id).secret_address == "Elsewhere"


def test_an_edit_cannot_take_back_a_reveal(db, night):
    stale = make_event(db, night)
    event = move(db, stale, reveal_at=timedelta(seconds=-1))
    assert not night.edit(stale, form())  # the form was opened before the address went out
    assert night.edit(event, form(reveal_hours_before=1))
    assert db.event(event.id).is_revealed


def test_edits_stop_when_doors_open(db, night):
    event = make_event(db, night)
    event = move(db, event, reveal_at=timedelta(hours=-3), event_start_at=timedelta(seconds=-1))
    assert not night.edit(event, form(secret_address="Elsewhere"))


def test_finished_events_are_closed(db, night):
    event = make_event(db, night)
    move(db, event, event_start_at=timedelta(days=-2))
    night.run()
    assert db.event(event.id).status == "completed"


# --- the host's list --------------------------------------------------------


def test_with_approval_on_nobody_gets_in_without_the_host(db, night, notifier):
    event = make_event(db, night, capacity=5, approval=True)
    ana, ben = rsvp(night, event, "ana"), rsvp(night, event, "ben")
    assert (ana.status, ben.status) == ("waitlisted", "waitlisted")
    assert db.admit(event.id, ben.id)
    assert not db.admit(event.id, ben.id)
    night.run()
    assert sorted(notifier.sent) == [
        ("pass:confirmed", "ben@example.com"),
        ("pass:waitlisted", "ana@example.com"),
    ]


def test_a_removed_guest_loses_their_pass_and_cannot_come_back(db, night, notifier):
    event = make_event(db, night)
    guest = rsvp(night, event, "a")
    assert db.remove_guest(event.id, guest.id)
    assert scan(night, event, guest).result == "removed"
    again, is_new = night.rsvp(event, "a", "a@example.com")
    assert (again.status, is_new) == ("removed", False)
    move(db, event, reveal_at=timedelta(seconds=-1))
    night.run()
    assert notifier.sent == []


def test_guests_of_another_event_cannot_be_touched(db, night):
    mine, other = make_event(db, night), make_event(db, night, approval=True)
    guest = rsvp(night, other, "a")
    assert not db.admit(mine.id, guest.id)
    assert not db.remove_guest(mine.id, guest.id)


def test_a_message_reaches_everyone_with_a_place_once(db, night, notifier):
    event = make_event(db, night, capacity=2)
    for name in "abc":
        rsvp(night, event, name)
    scan(night, event, db.guests_of(event.id)[0])
    night.run()
    notifier.sent.clear()

    assert night.post_message(event, "Bring a coat")
    assert not night.post_message(event, "And again")  # too soon
    notifier.failing = "b@example.com"
    night.run()
    notifier.failing = None
    rsvp(night, event, "late")
    db.promote_next(event.id)
    night.run()
    night.run()
    messages = [email for kind, email in notifier.sent if kind == "message:Bring a coat"]
    assert messages == ["a@example.com", "b@example.com"]


def test_guest_details_are_erased_a_month_after_the_event(db, night):
    old, recent = make_event(db, night), make_event(db, night)
    guest = rsvp(night, old, "Maya")
    rsvp(night, recent, "Sam")
    move(db, old, event_start_at=timedelta(days=-31))
    move(db, recent, event_start_at=timedelta(days=-29))
    night.run()
    [erased] = db.guests_of(old.id)
    assert "Maya" not in erased.model_dump_json()
    assert db.guest_by_token(guest.qr_token) is None
    assert db.headcount(old.id).confirmed == 1
    assert db.guests_of(recent.id)[0].name == "Sam"


def test_the_exported_list_is_safe_to_open_in_a_spreadsheet(db, night):
    event = make_event(db, night)
    night.rsvp(event, '=HYPERLINK("http://evil")', "a@example.com")
    assert "'=HYPERLINK" in night.guest_csv(event)


def test_a_database_from_an_earlier_version_is_brought_up_to_date(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    Database(url).init_schema()
    engine = create_engine(url)
    with engine.begin() as conn:
        for table, column in [("events", "approval"), ("events", "message"),
                              ("guests", "message_due_at")]:  # fmt: skip
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        conn.execute(text("INSERT INTO accounts VALUES ('h', 'h@example.com', 'x')"))
        columns = "id, account_id, slug, title, neighborhood, secret_address, timezone, "
        columns += "event_start_at, reveal_at, capacity, paper, status, created_at"
        when = "'2030-01-01T00:00:00.000000+00:00'"
        values = f"'e', 'h', 's', 't', 'n', 'a', 'UTC', {when}, {when}, 5, 'pink', 'live', 'x'"
        conn.execute(text(f"INSERT INTO events ({columns}) VALUES ({values})"))
    db = Database(url)
    db.init_schema()
    db.init_schema()
    assert db.event("e").approval is False
    assert Events(db, FakeNotifier()).rsvp(db.event("e"), "a", "a@example.com")[1]
    assert guests.c.message_due_at.nullable


# --- the door --------------------------------------------------------------


def test_a_pass_works_once_and_the_second_scan_shows_when(db, night):
    event = make_event(db, night)
    guest = rsvp(night, event, "Maya")
    first = scan(night, event, guest)
    second = scan(night, event, guest)
    assert (first.result, first.guest_name, first.checked_in) == ("valid", "Maya", 1)
    assert (second.result, second.checked_in) == ("already_scanned", 1)
    assert second.checked_in_at == first.checked_in_at


def test_two_phones_scanning_together_let_in_one_person(db, night):
    event = make_event(db, night)
    guest = rsvp(night, event, "Maya")
    barrier = threading.Barrier(8)
    results = []

    def attempt(i):
        barrier.wait()
        results.append(scan(night, event, guest, f"phone-{i}").result)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["already_scanned"] * 7 + ["valid"]


def test_repeating_a_scan_whose_answer_got_lost_stays_valid(db, night):
    event = make_event(db, night)
    guest = rsvp(night, event, "Maya")
    assert scan(night, event, guest, "scan-1").result == "valid"
    assert scan(night, event, guest, "scan-1").result == "valid"
    assert scan(night, event, guest, "scan-2").result == "already_scanned"
    assert db.headcount(event.id).checked_in == 1


def test_passes_that_should_not_work(db, night):
    event = make_event(db, night, capacity=1)
    other = make_event(db, night)
    inside, waiting = rsvp(night, event, "a"), rsvp(night, event, "b")
    assert scan(night, event, waiting).result == "waitlisted"
    assert scan(night, other, inside).result == "invalid"  # right pass, wrong party
    db.cancel_guest(inside.id)
    assert scan(night, event, inside).result == "cancelled"
    for request in ({"qr_token": "made-up"}, {"guest_id": "made-up"}, {}):
        assert night.check_in(event, CheckinRequest(**request)).result == "invalid"


def test_guests_can_be_checked_in_by_name(db, night):
    event = make_event(db, night)
    guest = rsvp(night, event, "Maya")
    assert night.check_in(event, CheckinRequest(guest_id=guest.id)).result == "valid"
    assert scan(night, event, guest).result == "already_scanned"


def test_the_door_list_holds_no_usable_passes_or_emails(db, night):
    event = make_event(db, night)
    guest = rsvp(night, event, "Maya")
    dumped = night.door_list(event).model_dump_json()
    assert guest.name in dumped
    assert guest.qr_token not in dumped
    assert guest.email not in dumped


# --- emails ----------------------------------------------------------------


@pytest.fixture
def outbox(db, monkeypatch):
    calls = []
    monkeypatch.setattr("app.notifier.resend.Emails.send", lambda *args: calls.append(args))
    settings = Settings(_env_file=None, demo_mode=False, resend_api_key="re_test")
    return Events(db, Notifier(settings)), calls


def test_early_emails_never_contain_the_address(db, outbox):
    night, calls = outbox
    event = make_event(db, night, capacity=1, entry_instructions="Blue door")
    rsvp(night, event, "a")
    rsvp(night, event, "b")
    night.run()
    assert len(calls) == 2
    for message, _ in calls:
        assert ADDRESS not in str(message)
        assert "Blue door" not in str(message)
        assert "attachments" not in message


def test_the_reveal_email_has_the_address_and_an_inline_pass(db, outbox):
    night, calls = outbox
    event = make_event(db, night, title="<b>Loud</b>", entry_instructions="Blue door")
    guest = rsvp(night, event, "a")
    move(db, event, reveal_at=timedelta(seconds=-1))
    night.run()
    [(message, options)] = calls
    assert ADDRESS in message["html"]
    assert "Blue door" in message["html"]
    assert "<b>Loud</b>" not in message["html"]
    [image] = message["attachments"]
    assert f'src="cid:{image["content_id"]}"' in message["html"]
    assert options == {"idempotency_key": f"reveal/{guest.id}/{guest.pass_requested_at}"}


# --- times -----------------------------------------------------------------


def test_local_times_are_read_and_shown_in_the_events_own_zone():
    year = datetime.now(UTC).year + 1
    summer = form(event_start_at=datetime(year, 7, 3, 22, 0), timezone="America/Chicago")
    columns = summer.columns()
    assert columns["event_start_at"].startswith(f"{year}-07-04T03:00")  # CDT is UTC-5
    assert columns["reveal_at"].startswith(f"{year}-07-04T01:00")
    winter = form(event_start_at=datetime(year, 12, 3, 22, 0), timezone="America/Chicago")
    assert winter.columns()["event_start_at"].startswith(f"{year}-12-04T04:00")  # CST is UTC-6


def test_event_labels(db, night):
    year = datetime.now(UTC).year + 1
    event = make_event(
        db, night, event_start_at=datetime(year, 7, 3, 22, 0), timezone="America/Chicago"
    )
    assert "Jul 3 at 10:00 PM CDT" in event.starts
    assert "Jul 3 at 8:00 PM CDT" in event.reveals
    assert (event.start_local, event.reveal_hours_before) == (f"{year}-07-03T22:00", 2)


def test_log_lines_are_redacted_including_tracebacks():
    formatter = RedactingFormatter("%(message)s", ["SECRET"])
    try:
        raise ValueError("token=SECRET")
    except ValueError as exc:
        info = (type(exc), exc, exc.__traceback__)
    record = logging.LogRecord("x", logging.ERROR, "", 0, "key=SECRET", None, info)
    line = formatter.format(record)
    assert "SECRET" not in line
    assert line.count("[redacted]") >= 2
