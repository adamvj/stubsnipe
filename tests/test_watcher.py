"""Core rules: when a watch triggers, when it must not, and how alerts are delivered."""

import logging
import threading

import httpx
import pytest

from app.config import RedactingFormatter, Settings
from app.db import Database
from app.notifier import Notifier
from app.providers import ProviderRegistry
from app.providers.base import (
    EventNotFound,
    EventProvider,
    PriceSnapshot,
    ProviderError,
    clean_price,
)
from app.providers.mock import DEMO_EVENTS, MockProvider
from app.providers.seatgeek import SeatGeekProvider
from app.providers.ticketmaster import TicketmasterProvider
from app.watcher import Watcher


class FakeProvider(EventProvider):
    """Serves whatever the test puts in `prices`. An exception is raised instead of returned."""

    name = "seatgeek"

    def __init__(self):
        self.prices: dict[str, float | None | Exception] = {}
        self.fetches = 0

    def parse_url(self, url):
        return None

    def fetch(self, external_id):
        self.fetches += 1
        price = self.prices[external_id]
        if isinstance(price, Exception):
            raise price
        return PriceSnapshot("Test Event", "Test Venue", price)


class FakeNotifier:
    def __init__(self):
        self.sent: list[str] = []
        self.failing = False

    def send_price_drop(self, watch):
        if self.failing:
            raise RuntimeError("email service down")
        self.sent.append(watch.id)


@pytest.fixture
def db(tmp_path):
    database = Database(f"sqlite:///{tmp_path}/test.db")
    database.init_schema()
    yield database
    database.close()


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def notifier():
    return FakeNotifier()


@pytest.fixture
def watcher(db, provider, notifier):
    return Watcher(db, ProviderRegistry([provider]), notifier)


def add_watch(db, event_id="e1", target=100.0, active=True, provider="seatgeek"):
    watch = db.create_watch(
        event_provider=provider,
        event_external_id=event_id,
        event_name="Test Event",
        event_url="https://seatgeek.com/test/concert/1",
        venue="Test Venue",
        target_price=target,
        contact_email="fan@example.com",
    )
    if active:
        db.activate(watch.id)
    return watch.id


# --- triggering ------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "status"), [(100.01, "active"), (100.0, "triggered"), (99.99, "triggered")]
)
def test_triggers_at_or_below_target(db, provider, watcher, notifier, price, status):
    watch_id = add_watch(db, target=100)
    provider.prices["e1"] = price

    summary = watcher.poll_all()

    watch = db.get_watch(watch_id)
    assert watch.status == status
    assert watch.last_seen_price == price
    assert summary.triggered == len(notifier.sent) == (status == "triggered")
    assert (watch.triggered_at is not None) == (status == "triggered")


def test_unpaid_watch_is_never_checked(db, provider, watcher):
    add_watch(db, active=False)
    provider.prices["e1"] = 1

    assert watcher.poll_all().checked == 0
    assert provider.fetches == 0


# --- unknown prices --------------------------------------------------------


def test_missing_price_is_recorded_and_never_triggers(db, provider, watcher, notifier):
    watch_id = add_watch(db)
    provider.prices["e1"] = None

    summary = watcher.poll_all()

    watch = db.get_watch(watch_id)
    assert (watch.status, watch.last_seen_price) == ("active", None)
    assert watch.last_checked_at is not None
    assert [(s.status, s.observed_price) for s in db.snapshots(watch_id)] == [
        ("missing_price", None)
    ]
    assert (summary.triggered, notifier.sent) == (0, [])


def test_missing_price_keeps_the_last_known_price(db, provider, watcher):
    watch_id = add_watch(db)
    provider.prices["e1"] = 150
    watcher.poll_all()
    provider.prices["e1"] = None
    watcher.poll_all()

    assert db.get_watch(watch_id).last_seen_price == 150


def test_a_stale_low_price_cannot_trigger_on_a_missing_reading(db, provider, watcher, notifier):
    watch_id = add_watch(db, target=100)
    db.record_check(watch_id, 50, "ok")  # recorded, but the trigger step never ran
    provider.prices["e1"] = None

    watcher.poll_all()

    assert db.get_watch(watch_id).status == "active"
    assert notifier.sent == []


@pytest.mark.parametrize("value", [None, 0, -5, float("nan"), float("inf"), True, "120", {}])
def test_unusable_prices_become_unknown(value):
    assert clean_price(value) is None


# --- one alert, delivered --------------------------------------------------


def test_alert_is_sent_once(db, provider, watcher, notifier):
    watch_id = add_watch(db)
    provider.prices["e1"] = 80

    for _ in range(3):
        watcher.poll_all()

    assert notifier.sent == [watch_id]
    assert len(db.snapshots(watch_id)) == 1  # a triggered watch is no longer polled


def test_only_one_concurrent_caller_wins_the_transition(db):
    watch_id = add_watch(db)
    db.record_check(watch_id, 80, "ok")
    barrier = threading.Barrier(8)
    wins = []

    def attempt():
        barrier.wait()
        wins.append(db.trigger(watch_id))

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(wins) == [False] * 7 + [True]


def test_failed_email_is_retried_until_it_sends(db, provider, watcher, notifier):
    watch_id = add_watch(db)
    provider.prices["e1"] = 80
    notifier.failing = True
    watcher.poll_all()
    assert db.get_watch(watch_id).status == "triggered"
    assert db.get_watch(watch_id).notified_at is None

    notifier.failing = False
    watcher.poll_all()
    watcher.poll_all()

    assert notifier.sent == [watch_id]
    assert db.get_watch(watch_id).notified_at is not None


def test_live_email_escapes_html_and_carries_an_idempotency_key(db, monkeypatch):
    calls = []
    monkeypatch.setattr("app.notifier.resend.Emails.send", lambda *args: calls.append(args))
    settings = Settings(_env_file=None, demo_mode=False, resend_api_key="re_test")
    watch_id = add_watch(db)
    db.record_check(watch_id, 80, "ok")
    watch = db.get_watch(watch_id).model_copy(update={"event_name": "<b>Band</b>"})

    Notifier(settings).send_price_drop(watch)

    [(params, options)] = calls
    assert params["to"] == ["fan@example.com"]
    assert "<b>Band</b>" not in params["html"]
    assert options == {"idempotency_key": f"price-drop/{watch_id}"}


# --- error isolation -------------------------------------------------------


@pytest.mark.parametrize("failure", [ProviderError("down"), KeyError("bug in an adapter")])
def test_one_failing_event_does_not_stop_the_others(db, provider, watcher, notifier, failure):
    broken, healthy = add_watch(db, "broken"), add_watch(db, "healthy")
    provider.prices = {"broken": failure, "healthy": 80}

    summary = watcher.poll_all()

    assert (summary.checked, summary.triggered, summary.errors) == (2, 1, 1)
    assert db.get_watch(broken).status == "active"
    assert db.snapshots(broken)[0].status == "error"
    assert notifier.sent == [healthy]


def test_watches_on_the_same_event_share_one_request(db, provider, watcher):
    add_watch(db, target=100)
    add_watch(db, target=50)
    provider.prices["e1"] = 80

    summary = watcher.poll_all()

    assert (summary.checked, summary.triggered, provider.fetches) == (2, 1, 1)


# --- mock provider ---------------------------------------------------------


def test_mock_prices_move_but_stay_near_the_baseline():
    mock = MockProvider(clock=lambda: 1_800_000_000)
    for event in DEMO_EVENTS:
        history = mock.history(event, points=500)
        assert len(set(history)) > 5
        assert all(abs(p / event.baseline - 1) < 0.1 for p in history)
        assert mock.fetch(event.id).lowest_price == history[-1]


def test_simulated_drop_only_affects_the_chosen_watch(db, notifier):
    watcher = Watcher(db, ProviderRegistry([MockProvider()]), notifier)
    event_id = DEMO_EVENTS[0].id
    chosen = add_watch(db, event_id, target=50, provider="mock")
    other = add_watch(db, event_id, target=60, provider="mock")

    watcher.simulate_drop(db.get_watch(chosen))
    watcher.poll_all()

    assert db.get_watch(chosen).status == "triggered"
    assert db.get_watch(other).status == "active"


# --- real provider adapters (network stubbed) ------------------------------


def stub_client(status=200, json=None, error=None):
    def handler(request):
        if error:
            raise error
        return httpx.Response(status, json=json)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_seatgeek_reads_the_lowest_price():
    body = {"title": "Show", "venue": {"name": "Hall"}, "stats": {"lowest_price": 74}}
    snapshot = SeatGeekProvider("cid", stub_client(json=body)).fetch("1")
    assert snapshot == PriceSnapshot("Show", "Hall", 74.0)


@pytest.mark.parametrize("stats", [{"lowest_price": None}, {}, None])
def test_seatgeek_without_a_price_is_unknown(stats):
    body = {"title": "Show", "venue": None, "stats": stats}
    assert SeatGeekProvider("cid", stub_client(json=body)).fetch("1").lowest_price is None


def test_ticketmaster_face_value_is_not_used_as_a_price():
    body = {
        "name": "Show",
        "priceRanges": [{"min": 20, "max": 90}],
        "_embedded": {"venues": [{"name": "Hall"}]},
    }
    snapshot = TicketmasterProvider("key", stub_client(json=body)).fetch("1")
    assert snapshot == PriceSnapshot("Show", "Hall", None)


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        (stub_client(404), EventNotFound),
        (stub_client(403), ProviderError),
        (stub_client(json=[]), ProviderError),
        (stub_client(error=httpx.ReadTimeout("https://x/?client_id=SECRET")), ProviderError),
    ],
)
def test_provider_failures_never_expose_the_key(client, expected):
    with pytest.raises(expected) as caught:
        SeatGeekProvider("SECRET", client).fetch("1")
    assert "SECRET" not in str(caught.value)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://seatgeek.com/band-tickets/austin/concert/6123456", "6123456"),
        ("https://www.seatgeek.com/band/concert/6123456?aid=1", "6123456"),
        ("https://seatgeek.com/band-tickets", None),
        ("https://seatgeek.com.evil.test/concert/6123456", None),
        ("https://seatgeek.com@evil.test/concert/6123456", None),
        ("https://notseatgeek.com/concert/6123456", None),
    ],
)
def test_seatgeek_url_parsing(url, expected):
    assert SeatGeekProvider("cid", stub_client()).parse_url(url) == expected


def test_log_lines_are_redacted_including_tracebacks():
    formatter = RedactingFormatter("%(message)s", ["SECRET"])
    try:
        raise ValueError("GET /?client_id=SECRET")
    except ValueError as exc:
        info = (type(exc), exc, exc.__traceback__)
    record = logging.LogRecord("x", logging.ERROR, "", 0, "key=SECRET", None, info)
    line = formatter.format(record)
    assert "SECRET" not in line
    assert line.count("[redacted]") >= 2
