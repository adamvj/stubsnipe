"""HTTP behaviour, end to end against a temporary SQLite database."""

import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import chart, create_app, interval_label, money
from app.providers.base import Leg, Offer, ProviderError, RouteNotFound
from app.providers.mock import DEMO_ROUTES

WEBHOOK_SECRET = "whsec_test"
TODAY = datetime.now(UTC).date()


READY_EXCEPT_FLIGHTS = {
    "demo_mode": False,
    "stripe_webhook_secret": "whsec_x",
    "resend_api_key": "re_x",
}


def day(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


def offer(price, stops=0):
    leg = Leg("Test Air", "TA 1", stops, datetime(2027, 3, 5, 9))
    return Offer(price, (leg,), carry_on=True)


def make_client(tmp_path, **overrides):
    settings = Settings(
        _env_file=None,
        **{
            "database_url": f"sqlite:///{tmp_path}/test.db",
            "enable_scheduler": False,
            "demo_mode": True,
            **overrides,
        },
    )
    return TestClient(create_app(settings), follow_redirects=False)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Keep the developer's own exported keys out of the tests."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def demo(tmp_path):
    with make_client(tmp_path) as client:
        yield client


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Demo off, Stripe test mode on, with Duffel and Stripe's network calls stubbed."""
    client = make_client(
        tmp_path,
        demo_mode=False,
        duffel_access_token="duffel_test_x",
        stripe_secret_key="sk_test_x",
        stripe_webhook_secret=WEBHOOK_SECRET,
        admin_token="letmein",
    )
    client.offers = [offer(450.0)]
    monkeypatch.setattr(client.app.state.services.provider, "search", lambda _: client.offers)

    client.sessions = []

    def create_session(**params):
        session = SimpleNamespace(
            id=f"cs_{len(client.sessions)}", url="https://checkout.stripe.test/pay", params=params
        )
        client.sessions.append(session)
        return session

    monkeypatch.setattr("app.payments.stripe.checkout.Session.create", create_session)
    with client:
        yield client


def new_watch(client, **fields):
    body = {
        "origin": "AUS",
        "destination": "CUN",
        "depart_date": day(60),
        "return_date": day(65),
        "nonstop_only": True,
        "include_carry_on": True,
        "max_price": 100,
        "contact_email": "fan@gmail.com",
        **fields,
    }
    return client.post("/api/watches", json=body)


def send_webhook(
    client,
    watch_id,
    *,
    secret=WEBHOOK_SECRET,
    kind="checkout.session.completed",
    payment_status="paid",
):
    session = {
        "object": "checkout.session",
        "payment_status": payment_status,
        "metadata": {"watch_id": watch_id},
    }
    payload = json.dumps(
        {"id": "evt_1", "object": "event", "type": kind, "data": {"object": session}}
    )
    now = int(time.time())
    digest = hmac.new(secret.encode(), f"{now}.{payload}".encode(), hashlib.sha256).hexdigest()
    return client.post(
        "/webhook/stripe", content=payload, headers={"Stripe-Signature": f"t={now},v1={digest}"}
    )


def status_of(client, watch_id):
    return client.get(f"/api/watches/{watch_id}").json()["status"]


# --- demo flow -------------------------------------------------------------


def test_health(demo):
    assert demo.get("/health").json() == {"status": "ok", "demo_mode": True}


def landing_presets(client):
    pattern = r'<script id="presets" type="application/json">(.+?)</script>'
    return json.loads(re.search(pattern, client.get("/").text, re.S).group(1))


def test_landing_page_presets_are_valid_watches(demo):
    page = demo.get("/").text
    assert all(route.cities in page for route in DEMO_ROUTES)
    presets = [preset["form"] for preset in landing_presets(demo)]
    assert len(presets) == 3
    for preset in presets:
        watch_id = new_watch(demo, **preset).json()["watch_id"]
        demo.get(f"/demo/checkout/{watch_id}")
        assert status_of(demo, watch_id) == "active"  # not already within the suggested limit


def test_app_name_is_one_setting(tmp_path):
    with make_client(tmp_path, app_name="FareSnipe") as client:
        watch_id = new_watch(client).json()["watch_id"]
        pages = client.get("/").text + client.get(f"/watch/{watch_id}").text
        assert "FareSnipe" in pages
        assert "StubSnipe" not in pages


def test_full_demo_flow(demo):
    created = new_watch(demo)
    assert created.status_code == 201
    watch_id = created.json()["watch_id"]
    assert status_of(demo, watch_id) == "pending_payment"

    paid = demo.get(created.json()["checkout_url"])
    assert (paid.status_code, paid.headers["location"]) == (303, f"/watch/{watch_id}?activated=1")
    detail = demo.get(f"/api/watches/{watch_id}").json()
    assert detail["status"] == "active"
    assert detail["last_seen_price"] > 100
    assert "nonstop" in detail["matched_flight_summary"]
    assert "Simulate Price Drop" in demo.get(f"/watch/{watch_id}").text

    dropped = demo.post(f"/api/demo/drop-price/{watch_id}")
    assert dropped.json() == {"checked": 1, "triggered": 1, "errors": 0}
    detail = demo.get(f"/api/watches/{watch_id}").json()
    assert detail["status"] == "triggered"
    assert detail["last_seen_price"] <= 100
    assert [s["status"] for s in detail["price_snapshots"]] == ["ok", "ok"]
    page = demo.get(f"/watch/{watch_id}").text
    assert "The alert email" in page
    assert detail["matched_flight_summary"] in page
    assert "Simulate Price Drop" not in page

    assert demo.post(f"/api/demo/drop-price/{watch_id}").status_code == 409


def test_poll_now_reports_counts(demo):
    demo.get(new_watch(demo).json()["checkout_url"])
    assert demo.post("/api/admin/poll-now").json() == {"checked": 1, "triggered": 0, "errors": 0}


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"max_price": 0}, "max_price"),
        ({"max_price": "NaN"}, "max_price"),
        ({"contact_email": "nope"}, "contact_email"),
        ({"origin": "AUSTIN"}, "origin"),
        ({"destination": "aus"}, "destination"),
        ({"depart_date": day(-3)}, "depart_date"),
        ({"depart_date": day(400)}, "depart_date"),
        ({"return_date": day(59)}, "return_date"),
        ({"earliest_depart_hour": 24}, "earliest_depart_hour"),
        ({"earliest_depart_hour": 12, "latest_depart_hour": 12}, "latest_depart_hour"),
    ],
)
def test_bad_input_names_the_field(demo, fields, field):
    response = new_watch(demo, **fields)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][-1] == field


def test_airport_codes_are_tidied_and_one_way_works(demo):
    watch_id = new_watch(demo, origin=" aus ", return_date=None).json()["watch_id"]
    detail = demo.get(f"/api/watches/{watch_id}").json()
    assert (detail["origin"], detail["return_date"]) == ("AUS", None)
    assert "one way" in demo.get(f"/watch/{watch_id}").text


def test_demo_explains_which_routes_it_has(demo):
    response = new_watch(demo, destination="LHR")
    assert response.status_code == 404
    assert "AUS to CUN" in response.json()["detail"]


def test_unknown_watch(demo):
    assert demo.get("/api/watches/nope").status_code == 404
    page = demo.get("/watch/nope")
    assert page.status_code == 404
    assert "doesn&#39;t exist" in page.text


def test_public_responses_hide_private_fields(demo):
    watch_id = new_watch(demo).json()["watch_id"]
    body = demo.get(f"/api/watches/{watch_id}").text
    assert "fan@gmail.com" not in body
    assert "f***@gmail.com" in body
    assert "stripe_session_id" not in body
    assert "fan@gmail.com" not in demo.get(f"/watch/{watch_id}").text


# --- paid flow -------------------------------------------------------------


def test_payment_activates_the_watch(live):
    created = new_watch(live).json()
    watch_id = created["watch_id"]
    assert created["checkout_url"] == "https://checkout.stripe.test/pay"
    params = live.sessions[0].params
    assert params["line_items"][0]["price_data"]["unit_amount"] == 500
    assert params["metadata"] == {"watch_id": watch_id}

    assert send_webhook(live, watch_id).status_code == 200

    detail = live.get(f"/api/watches/{watch_id}").json()
    assert detail["status"] == "active"
    assert len(detail["price_snapshots"]) == 1  # checked right away


def test_replayed_webhook_does_not_reactivate(live):
    watch_id = new_watch(live, max_price=500).json()["watch_id"]
    for _ in range(2):
        assert send_webhook(live, watch_id).status_code == 200
    assert status_of(live, watch_id) == "triggered"
    assert len(live.get(f"/api/watches/{watch_id}").json()["price_snapshots"]) == 1


def test_forged_webhook_is_rejected(live):
    watch_id = new_watch(live).json()["watch_id"]
    assert send_webhook(live, watch_id, secret="whsec_wrong").status_code == 400
    assert live.post("/webhook/stripe", content="{}").status_code == 400
    assert status_of(live, watch_id) == "pending_payment"


def test_unsettled_payment_waits_for_the_money(live):
    watch_id = new_watch(live).json()["watch_id"]
    send_webhook(live, watch_id, payment_status="unpaid")
    assert status_of(live, watch_id) == "pending_payment"
    send_webhook(live, watch_id, kind="checkout.session.async_payment_succeeded")
    assert status_of(live, watch_id) == "active"


def test_nobody_is_charged_when_there_are_no_flights(live):
    live.offers = []
    assert new_watch(live).status_code == 422
    assert live.sessions == []


def test_a_watch_can_be_bought_before_any_flight_fits(live):
    live.offers = [offer(50, stops=1)]
    watch_id = new_watch(live, nonstop_only=True).json()["watch_id"]
    send_webhook(live, watch_id)
    detail = live.get(f"/api/watches/{watch_id}").json()
    assert (detail["status"], detail["last_seen_price"]) == ("active", None)
    assert "No match" in live.get(f"/watch/{watch_id}").text


@pytest.mark.parametrize(
    ("stripe_status", "expected_url", "sessions"),
    [
        ("open", "https://checkout.stripe.test/open", 1),
        ("complete", "http://localhost:8080/watch/{id}?activated=1", 1),
        ("expired", "https://checkout.stripe.test/pay", 2),
    ],
)
def test_resuming_checkout_never_double_charges(
    live, monkeypatch, stripe_status, expected_url, sessions
):
    watch_id = new_watch(live).json()["watch_id"]
    earlier = SimpleNamespace(status=stripe_status, url="https://checkout.stripe.test/open")
    monkeypatch.setattr("app.payments.stripe.checkout.Session.retrieve", lambda *a, **k: earlier)

    resumed = live.post(f"/api/watches/{watch_id}/checkout").json()

    assert resumed["checkout_url"] == expected_url.format(id=watch_id)
    assert len(live.sessions) == sessions


def test_resuming_a_paid_watch_is_refused(live):
    watch_id = new_watch(live).json()["watch_id"]
    send_webhook(live, watch_id)
    assert live.post(f"/api/watches/{watch_id}/checkout").status_code == 409


@pytest.mark.parametrize(
    ("error", "status"), [(ProviderError("down"), 502), (RouteNotFound("No such route"), 404)]
)
def test_search_failures_are_explained(live, monkeypatch, error, status):
    def fail(_):
        raise error

    monkeypatch.setattr(live.app.state.services.provider, "search", fail)
    assert new_watch(live).status_code == status


# --- guards ----------------------------------------------------------------


def test_demo_routes_are_closed_outside_demo_mode(live):
    watch_id = new_watch(live).json()["watch_id"]
    assert live.post(f"/api/demo/drop-price/{watch_id}").status_code == 404
    assert live.get(f"/demo/checkout/{watch_id}").status_code == 404
    assert status_of(live, watch_id) == "pending_payment"


def test_poll_now_needs_the_admin_token_outside_demo_mode(live):
    assert live.post("/api/admin/poll-now").status_code == 403
    assert live.post("/api/admin/poll-now", headers={"X-Admin-Token": "no"}).status_code == 403
    assert live.post("/api/admin/poll-now", headers={"X-Admin-Token": "letmein"}).status_code == 200


def test_missing_stripe_key_does_not_mean_free_outside_demo_mode(tmp_path, monkeypatch):
    with make_client(tmp_path, demo_mode=False, duffel_access_token="duffel_test_x") as client:
        provider = client.app.state.services.provider
        monkeypatch.setattr(provider, "search", lambda _: [offer(150.0)])
        assert new_watch(client).status_code == 503


@pytest.mark.parametrize(
    "overrides",
    [
        {"demo_mode": True},
        {"demo_mode": False},
        {"demo_mode": False, "stripe_webhook_secret": "whsec_x"},
        {**READY_EXCEPT_FLIGHTS},
        {**READY_EXCEPT_FLIGHTS, "duffel_access_token": "duffel_test_x"},
    ],
)
def test_live_stripe_key_requires_working_delivery(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, stripe_secret_key="sk_live_x", **overrides)


def test_live_configuration_is_accepted():
    Settings(
        _env_file=None,
        stripe_secret_key="sk_live_x",
        duffel_access_token="duffel_live_x",
        **READY_EXCEPT_FLIGHTS,
    )


@pytest.mark.parametrize(
    ("fields", "seconds"),
    [
        ({"demo_mode": True}, 60),
        ({"demo_mode": False}, 900),
        ({"demo_mode": False, "poll_interval_seconds": 3600}, 3600),
    ],
)
def test_poll_interval_defaults(fields, seconds):
    assert Settings(_env_file=None, **fields).poll_seconds == seconds


def test_scheduler_polls_in_the_background(tmp_path, monkeypatch):
    client = make_client(tmp_path, enable_scheduler=True, poll_interval_seconds=5)
    polls = []
    # Patched before startup, which is when the job is registered.
    monkeypatch.setattr(client.app.state.services.watcher, "poll_all", lambda: polls.append(1))
    with client:
        deadline = time.time() + 8
        while not polls and time.time() < deadline:
            time.sleep(0.1)
    assert polls


# --- display helpers -------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "text"), [(None, "—"), (148, "$148"), (148.5, "$148.50"), (1200, "$1,200")]
)
def test_money(value, text):
    assert money(value) == text


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(60, "every minute"), (900, "every 15 minutes"), (45, "every 45 seconds")],
)
def test_interval_label(seconds, text):
    assert interval_label(seconds) == text


def test_chart_leaves_a_gap_for_unknown_prices():
    assert chart([None], 5) is None
    assert chart([10, None, 12], 5)["path"].count("M") == 2


@pytest.mark.parametrize("prices", [[10], [10, 9], [500, 12]])
def test_chart_is_above_the_limit_line_until_the_price_is_within_it(prices):
    over, within = chart(prices, 5), chart([*prices, 4], 5)
    assert over["end_y"] < over["target_y"] < 90  # SVG y grows downward
    assert within["end_y"] > within["target_y"]


def test_static_files_are_served_and_versioned(demo):
    page = demo.get("/").text
    urls = re.findall(r'(?:href|src)="(/static/[^"]+)"', page)
    assert any("site.css?v=" in url for url in urls)
    for url in urls:
        assert demo.get(url).status_code == 200


def test_pages_load_nothing_from_other_sites(demo):
    created = new_watch(demo).json()
    demo.get(created["checkout_url"])
    demo.post(f"/api/demo/drop-price/{created['watch_id']}")
    for path in ("/", f"/watch/{created['watch_id']}"):
        page = demo.get(path).text
        assert not re.findall(r'<(?:script|link|img)[^>]+(?:src|href)="https?:', page)


def test_paying_customers_start_with_an_empty_form(live):
    page = live.get("/").text
    assert 'data-prefill="no"' in page
    assert "simulated flights, not live fares" in page
