"""Core rules: which flights count, when a watch triggers, and how alerts are delivered."""

import json
import logging
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import RedactingFormatter, Settings
from app.db import Database
from app.notifier import Notifier
from app.providers.base import (
    FlightProvider,
    FlightQuery,
    FlightRules,
    Leg,
    Offer,
    ProviderError,
    RouteNotFound,
    cheapest_match,
    clean_price,
)
from app.providers.duffel import DuffelProvider
from app.providers.mock import DEMO_ROUTES, MockProvider
from app.watcher import Watcher

DEPART = (datetime.now(UTC).date() + timedelta(days=60)).isoformat()


def offer(price, *, stops=0, carry_on=True, hour=9, minute=0, return_stops=None):
    day = datetime.fromisoformat(DEPART)
    legs = [Leg("Test Air", "TA 1", stops, day.replace(hour=hour, minute=minute))]
    if return_stops is not None:
        legs.append(Leg("Test Air", "TA 2", return_stops, day + timedelta(days=5)))
    return Offer(price, tuple(legs), carry_on, "https://example.com/book")


class FakeProvider(FlightProvider):
    """Serves the offers a test sets per destination. An exception is raised instead."""

    name = "duffel"

    def __init__(self):
        self.offers: dict[str, list[Offer] | Exception] = {}
        self.searches = 0

    def search(self, query):
        self.searches += 1
        result = self.offers[query.destination]
        if isinstance(result, Exception):
            raise result
        return result


class FakeNotifier:
    def __init__(self):
        self.sent: list[str] = []
        self.failing = False

    def send_flight_alert(self, watch):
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
    return Watcher(db, provider, notifier)


def add_watch(db, destination="CUN", *, max_price=300.0, active=True, **fields):
    values = {
        "provider": "duffel",
        "origin": "AUS",
        "destination": destination,
        "depart_date": DEPART,
        "contact_email": "fan@example.com",
        "max_price": max_price,
        **fields,
    }
    watch = db.create_watch(**values)
    if active:
        db.activate(watch.id)
    return watch.id


# --- rules -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("rules", "cheap_but_wrong"),
    [
        ({"nonstop_only": True}, offer(50, stops=1)),
        ({"nonstop_only": True}, offer(50, stops=0, return_stops=1)),
        ({"include_carry_on": True}, offer(50, carry_on=False)),
        ({"earliest_depart_hour": 8}, offer(50, hour=7, minute=59)),
        ({"latest_depart_hour": 12}, offer(50, hour=12, minute=1)),
    ],
)
def test_a_cheap_flight_that_breaks_a_rule_never_triggers(
    db, provider, watcher, notifier, rules, cheap_but_wrong
):
    watch_id = add_watch(db, max_price=300, **rules)
    provider.offers["CUN"] = [cheap_but_wrong]
    watcher.poll_all()
    watch = db.get_watch(watch_id)
    assert (watch.status, watch.last_seen_price, notifier.sent) == ("active", None, [])

    # A pricier flight that fits is still over budget, and the cheap one must not leak in.
    provider.offers["CUN"] = [cheap_but_wrong, offer(400)]
    watcher.poll_all()
    assert db.get_watch(watch_id).status == "active"
    assert db.get_watch(watch_id).last_seen_price == 400

    # Same rules, same budget: a flight that fits both does trigger.
    provider.offers["CUN"] = [cheap_but_wrong, offer(250)]
    watcher.poll_all()
    watch = db.get_watch(watch_id)
    assert (watch.status, watch.last_seen_price) == ("triggered", 250)
    assert "nonstop" in watch.matched_flight_summary
    assert watch.booking_url == "https://example.com/book"
    assert notifier.sent == [watch_id]


def test_departure_window_includes_both_ends():
    rules = FlightRules(earliest_depart_hour=8, latest_depart_hour=12)
    assert rules.allow(offer(1, hour=8))
    assert rules.allow(offer(1, hour=12))


def test_no_rules_allows_everything():
    assert FlightRules().allow(offer(1, stops=2, carry_on=False, hour=3))
    assert FlightRules().labels == []


def test_rule_labels_read_naturally():
    assert FlightRules(True, True, 0, 12).labels == [
        "Nonstop only",
        "Carry-on included",
        "Departs 12 AM to 12 PM",
    ]


def test_snapshot_says_why_nothing_matched():
    nonstop = FlightRules(nonstop_only=True)
    assert cheapest_match([], nonstop).raw_status == "no_offers"
    assert cheapest_match([offer(50, stops=1)], nonstop).raw_status == "no_match"
    assert cheapest_match([offer(90), offer(50)], nonstop).lowest_price == 50


# --- triggering ------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "status"), [(300.01, "active"), (300.0, "triggered"), (299.99, "triggered")]
)
def test_triggers_at_or_below_the_limit(db, provider, watcher, notifier, price, status):
    watch_id = add_watch(db, max_price=300)
    provider.offers["CUN"] = [offer(price)]

    summary = watcher.poll_all()

    watch = db.get_watch(watch_id)
    assert (watch.status, watch.last_seen_price) == (status, price)
    assert summary.triggered == len(notifier.sent) == (status == "triggered")
    assert (watch.triggered_at is not None) == (status == "triggered")


def test_unpaid_watch_is_never_searched(db, provider, watcher):
    add_watch(db, active=False)
    assert watcher.poll_all().checked == 0
    assert provider.searches == 0


# --- no matching price -----------------------------------------------------


def test_no_match_is_recorded_and_never_triggers(db, provider, watcher, notifier):
    watch_id = add_watch(db, nonstop_only=True)
    provider.offers["CUN"] = [offer(10, stops=1)]

    summary = watcher.poll_all()

    assert db.get_watch(watch_id).last_checked_at is not None
    assert [(s.status, s.observed_price) for s in db.snapshots(watch_id)] == [
        ("missing_price", None)
    ]
    assert (summary.triggered, summary.errors, notifier.sent) == (0, 0, [])


def test_no_match_keeps_the_last_known_match(db, provider, watcher):
    watch_id = add_watch(db)
    provider.offers["CUN"] = [offer(350)]
    watcher.poll_all()
    provider.offers["CUN"] = []
    watcher.poll_all()

    assert db.get_watch(watch_id).last_seen_price == 350


def test_a_stale_low_price_cannot_trigger_when_nothing_matches(db, provider, watcher, notifier):
    watch_id = add_watch(db, max_price=300)
    # Recorded, but the trigger step never ran.
    db.record_check(watch_id, cheapest_match([offer(50)], FlightRules()))
    provider.offers["CUN"] = []

    watcher.poll_all()

    assert db.get_watch(watch_id).status == "active"
    assert notifier.sent == []


@pytest.mark.parametrize("value", [None, 0, -5, float("nan"), float("inf"), True, "120", {}])
def test_unusable_prices_become_unknown(value):
    assert clean_price(value) is None
    assert cheapest_match([offer(value)], FlightRules()).lowest_price is None


# --- one alert, delivered --------------------------------------------------


def test_alert_is_sent_once(db, provider, watcher, notifier):
    watch_id = add_watch(db)
    provider.offers["CUN"] = [offer(200)]

    for _ in range(3):
        watcher.poll_all()

    assert notifier.sent == [watch_id]
    assert len(db.snapshots(watch_id)) == 1  # a triggered watch is no longer polled


def test_only_one_concurrent_caller_wins_the_transition(db):
    watch_id = add_watch(db)
    db.record_check(watch_id, cheapest_match([offer(200)], FlightRules()))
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


def test_a_late_check_cannot_change_the_flight_that_triggered(db):
    watch_id = add_watch(db)
    db.record_check(watch_id, cheapest_match([offer(200)], FlightRules()))
    db.trigger(watch_id)
    db.record_check(watch_id, cheapest_match([offer(999, stops=1)], FlightRules()))

    watch = db.get_watch(watch_id)
    assert watch.last_seen_price == 200
    assert "nonstop" in watch.matched_flight_summary


def test_failed_email_is_retried_until_it_sends(db, provider, watcher, notifier):
    watch_id = add_watch(db)
    provider.offers["CUN"] = [offer(200)]
    notifier.failing = True
    watcher.poll_all()
    assert db.get_watch(watch_id).status == "triggered"
    assert db.get_watch(watch_id).notified_at is None

    notifier.failing = False
    watcher.poll_all()
    watcher.poll_all()

    assert notifier.sent == [watch_id]
    assert db.get_watch(watch_id).notified_at is not None


def test_live_email_names_the_flight_escapes_html_and_is_idempotent(db, monkeypatch):
    calls = []
    monkeypatch.setattr("app.notifier.resend.Emails.send", lambda *args: calls.append(args))
    settings = Settings(_env_file=None, demo_mode=False, resend_api_key="re_test")
    watch_id = add_watch(db, nonstop_only=True)
    db.record_check(watch_id, cheapest_match([offer(200)], FlightRules()))
    watch = db.get_watch(watch_id)
    watch.matched_flight_summary += " <b>x</b>"

    Notifier(settings).send_flight_alert(watch)

    [(params, options)] = calls
    assert params["to"] == ["fan@example.com"]
    assert "Test Air TA 1, nonstop" in params["html"]
    assert "Nonstop only" in params["html"]
    assert "<b>x</b>" not in params["html"]
    assert options == {"idempotency_key": f"flight-alert/{watch_id}"}


# --- isolation, sharing and expiry -----------------------------------------


@pytest.mark.parametrize("failure", [ProviderError("down"), KeyError("bug in an adapter")])
def test_one_failing_search_does_not_stop_the_others(db, provider, watcher, notifier, failure):
    broken, healthy = add_watch(db, "JFK"), add_watch(db, "CUN")
    provider.offers = {"JFK": failure, "CUN": [offer(200)]}

    summary = watcher.poll_all()

    assert (summary.checked, summary.triggered, summary.errors) == (2, 1, 1)
    assert db.get_watch(broken).status == "active"
    assert db.snapshots(broken)[0].status == "error"
    assert notifier.sent == [healthy]


def test_watches_on_one_route_share_a_search_but_keep_their_own_rules(db, provider, watcher):
    relaxed = add_watch(db)
    strict = add_watch(db, nonstop_only=True)
    provider.offers["CUN"] = [offer(200, stops=1)]

    summary = watcher.poll_all()

    assert (summary.checked, provider.searches) == (2, 1)
    assert db.get_watch(relaxed).status == "triggered"
    assert db.get_watch(strict).status == "active"


def test_watch_ends_after_departure_and_stops_searching(db, provider, watcher):
    today = datetime.now(UTC).date()
    departed = add_watch(db, depart_date=(today - timedelta(days=2)).isoformat())
    yesterday = add_watch(db, depart_date=(today - timedelta(days=1)).isoformat())
    provider.offers["CUN"] = []

    assert watcher.poll_all().checked == 1

    assert db.get_watch(departed).status == "expired"
    assert db.get_watch(yesterday).status == "active"  # may still be that day somewhere


# --- demo provider ---------------------------------------------------------


@pytest.mark.parametrize("route", DEMO_ROUTES)
def test_demo_prices_move_and_cheaper_flights_break_the_rules(route):
    now = 1_800_000_000
    mock = MockProvider(clock=lambda: now)
    query = route.preset(datetime.now(UTC).date())
    matching = []
    for _ in range(500):
        offers = mock.search(query)
        best = cheapest_match(offers, route.rules).lowest_price
        assert cheapest_match(offers, FlightRules()).lowest_price < best
        matching.append(best)
        now += 1800

    assert len(set(matching)) > 5
    assert max(matching) / min(matching) < 1.25


@pytest.mark.parametrize(
    "rules",
    [
        {"nonstop_only": True, "include_carry_on": True},
        {"earliest_depart_hour": 20},
        {"latest_depart_hour": 3},
        {"nonstop_only": True, "earliest_depart_hour": 1, "latest_depart_hour": 2},
    ],
)
def test_simulated_drop_fits_the_rules_and_only_affects_its_watch(db, notifier, rules):
    watcher = Watcher(db, MockProvider(), notifier)
    chosen = add_watch(db, max_price=60, provider="mock", **rules)
    other = add_watch(db, max_price=60, provider="mock", **rules)

    watcher.simulate_drop(db.get_watch(chosen))
    watcher.poll_all()

    assert db.get_watch(chosen).status == "triggered"
    assert db.get_watch(chosen).last_seen_price == 55.2
    assert db.get_watch(other).status == "active"


# --- Duffel adapter (network stubbed) --------------------------------------

QUERY = FlightQuery("AUS", "CUN", "2027-03-05", "2027-03-10")


def segment(departs, number, *, carry_on=1, operator="American Airlines"):
    return {
        "departing_at": departs,
        "marketing_carrier": {"name": "American Airlines", "iata_code": "AA"},
        "marketing_carrier_flight_number": number,
        "operating_carrier": {"name": operator},
        "passengers": [{"baggages": [{"type": "carry_on", "quantity": carry_on}]}],
    }


def duffel_offer(amount="310.50", currency="USD", slices=None):
    slices = slices or [
        [segment("2027-03-05T08:15:00", "10")],
        [segment("2027-03-10T15:00:00", "11")],
    ]
    return {
        "total_amount": amount,
        "total_currency": currency,
        "slices": [{"segments": segments} for segments in slices],
    }


def duffel(status=201, body=None, error=None, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if error:
            raise error
        return httpx.Response(status, json=body)

    return DuffelProvider("SECRET", httpx.Client(transport=httpx.MockTransport(handler)))


def test_duffel_request_and_offer_parsing():
    seen = []
    provider = duffel(body={"data": {"offers": [duffel_offer()]}}, seen=seen)

    [found] = provider.search(QUERY)

    assert (found.price, found.carry_on, found.booking_url) == (310.5, True, None)
    assert found.summary == (
        "American Airlines AA 10, nonstop, departs Fri Mar 5, 8:15 AM. "
        "Return: American Airlines AA 11, nonstop, departs Wed Mar 10, 3:00 PM"
    )
    sent = json.loads(seen[0].content)["data"]
    assert [s["departure_date"] for s in sent["slices"]] == ["2027-03-05", "2027-03-10"]
    assert sent["slices"][1]["origin"] == "CUN"
    assert seen[0].headers["Duffel-Version"] == "v2"
    assert "SECRET" not in str(seen[0].url)


def test_duffel_connections_bags_and_operating_airline():
    connecting = [
        [
            segment("2027-03-05T06:00:00", "10", operator="SkyWest"),
            segment("2027-03-05T10:00:00", "20", carry_on=0),
        ]
    ]
    [found] = duffel(body={"data": {"offers": [duffel_offer(slices=connecting)]}}).search(QUERY)
    assert found.legs[0].stops == 1
    assert not found.carry_on  # every flight must include it
    assert "AA 10 / AA 20" in found.summary
    assert "operated by SkyWest" in found.summary


def test_duffel_skips_bad_offers_but_reports_when_all_are_bad():
    euros, broken = duffel_offer(currency="EUR"), {"total_currency": "USD"}
    mixed = duffel(body={"data": {"offers": [euros, broken, duffel_offer()]}})
    assert len(mixed.search(QUERY)) == 1
    with pytest.raises(ProviderError):
        duffel(body={"data": {"offers": [euros, broken]}}).search(QUERY)
    assert duffel(body={"data": {"offers": []}}).search(QUERY) == []


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (duffel(422, {}), RouteNotFound),
        (duffel(401, {}), ProviderError),
        (duffel(body=[]), ProviderError),
        (duffel(error=httpx.ReadTimeout("SECRET")), ProviderError),
    ],
)
def test_duffel_failures_never_expose_the_token(provider, expected):
    with pytest.raises(expected) as caught:
        provider.search(QUERY)
    assert "SECRET" not in str(caught.value)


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
