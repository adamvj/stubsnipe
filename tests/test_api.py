"""HTTP behaviour, end to end against a temporary SQLite database."""

import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import chart, create_app, money
from app.providers.base import PriceSnapshot, ProviderError
from app.providers.mock import DEMO_EVENTS

WEBHOOK_SECRET = "whsec_test"
SEATGEEK_URL = "https://seatgeek.com/band-tickets/austin/concert/6123456"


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
    """Demo off, Stripe test mode on, with SeatGeek and Stripe's network calls stubbed."""
    client = make_client(
        tmp_path,
        demo_mode=False,
        seatgeek_client_id="cid",
        stripe_secret_key="sk_test_x",
        stripe_webhook_secret=WEBHOOK_SECRET,
        admin_token="letmein",
    )
    provider = client.app.state.services.providers.get("seatgeek")
    client.event = PriceSnapshot("Band", "Hall", 150.0)
    monkeypatch.setattr(provider, "fetch", lambda _: client.event)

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


def new_watch(client, url=DEMO_EVENTS[0].url, target=50, email="fan@gmail.com"):
    return client.post(
        "/api/watches", json={"event_url": url, "target_price": target, "contact_email": email}
    )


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


def test_landing_page_lists_the_demo_events(demo):
    page = demo.get("/").text
    assert all(event.name in page for event in DEMO_EVENTS)


def test_full_demo_flow(demo):
    created = new_watch(demo)
    assert created.status_code == 201
    watch_id = created.json()["watch_id"]
    assert status_of(demo, watch_id) == "pending_payment"

    paid = demo.get(created.json()["checkout_url"])
    assert (paid.status_code, paid.headers["location"]) == (303, f"/watch/{watch_id}?activated=1")
    detail = demo.get(f"/api/watches/{watch_id}").json()
    assert detail["status"] == "active"
    assert detail["last_seen_price"] > 50
    assert "Simulate Price Drop" in demo.get(f"/watch/{watch_id}").text

    dropped = demo.post(f"/api/demo/drop-price/{watch_id}")
    assert dropped.json() == {"checked": 1, "triggered": 1, "errors": 0}
    detail = demo.get(f"/api/watches/{watch_id}").json()
    assert detail["status"] == "triggered"
    assert detail["last_seen_price"] <= 50
    assert [s["status"] for s in detail["price_snapshots"]] == ["ok", "ok"]
    page = demo.get(f"/watch/{watch_id}").text
    assert "The alert email" in page
    assert "Simulate Price Drop" not in page

    assert demo.post(f"/api/demo/drop-price/{watch_id}").status_code == 409


def test_poll_now_reports_counts(demo):
    demo.get(new_watch(demo, target=50).json()["checkout_url"])
    assert demo.post("/api/admin/poll-now").json() == {"checked": 1, "triggered": 0, "errors": 0}


@pytest.mark.parametrize(
    "fields",
    [
        {"target": 0},
        {"target": -1},
        {"target": "NaN"},
        {"email": "nope"},
        {"url": "not a url"},
        {"url": "javascript:alert(1)"},
        {"url": "https://example.com/event/1"},
        {"url": SEATGEEK_URL},  # valid, but no SeatGeek key is configured
    ],
)
def test_bad_input_is_rejected(demo, fields):
    assert new_watch(demo, **fields).status_code == 422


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
    created = new_watch(live, SEATGEEK_URL, target=100).json()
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
    watch_id = new_watch(live, SEATGEEK_URL, target=200).json()["watch_id"]
    for _ in range(2):
        assert send_webhook(live, watch_id).status_code == 200
    assert status_of(live, watch_id) == "triggered"
    assert len(live.get(f"/api/watches/{watch_id}").json()["price_snapshots"]) == 1


def test_forged_webhook_is_rejected(live):
    watch_id = new_watch(live, SEATGEEK_URL).json()["watch_id"]
    assert send_webhook(live, watch_id, secret="whsec_wrong").status_code == 400
    assert live.post("/webhook/stripe", content="{}").status_code == 400
    assert status_of(live, watch_id) == "pending_payment"


def test_unsettled_payment_waits_for_the_money(live):
    watch_id = new_watch(live, SEATGEEK_URL).json()["watch_id"]
    send_webhook(live, watch_id, payment_status="unpaid")
    assert status_of(live, watch_id) == "pending_payment"
    send_webhook(live, watch_id, kind="checkout.session.async_payment_succeeded")
    assert status_of(live, watch_id) == "active"


def test_nobody_is_charged_when_there_is_no_price(live):
    live.event = PriceSnapshot("Band", "Hall", None)
    assert new_watch(live, SEATGEEK_URL).status_code == 422
    assert live.sessions == []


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
    watch_id = new_watch(live, SEATGEEK_URL).json()["watch_id"]
    earlier = SimpleNamespace(status=stripe_status, url="https://checkout.stripe.test/open")
    monkeypatch.setattr("app.payments.stripe.checkout.Session.retrieve", lambda *a, **k: earlier)

    resumed = live.post(f"/api/watches/{watch_id}/checkout").json()

    assert resumed["checkout_url"] == expected_url.format(id=watch_id)
    assert len(live.sessions) == sessions


def test_resuming_a_paid_watch_is_refused(live):
    watch_id = new_watch(live, SEATGEEK_URL, target=100).json()["watch_id"]
    send_webhook(live, watch_id)
    assert live.post(f"/api/watches/{watch_id}/checkout").status_code == 409


def test_provider_outage_is_a_502(live, monkeypatch):
    def fail(_):
        raise ProviderError("down")

    monkeypatch.setattr(live.app.state.services.providers.get("seatgeek"), "fetch", fail)
    assert new_watch(live, SEATGEEK_URL).status_code == 502


# --- guards ----------------------------------------------------------------


def test_demo_routes_are_closed_outside_demo_mode(live):
    watch_id = new_watch(live, SEATGEEK_URL).json()["watch_id"]
    assert live.post(f"/api/demo/drop-price/{watch_id}").status_code == 404
    assert live.get(f"/demo/checkout/{watch_id}").status_code == 404
    assert status_of(live, watch_id) == "pending_payment"


def test_poll_now_needs_the_admin_token_outside_demo_mode(live):
    assert live.post("/api/admin/poll-now").status_code == 403
    assert live.post("/api/admin/poll-now", headers={"X-Admin-Token": "no"}).status_code == 403
    assert live.post("/api/admin/poll-now", headers={"X-Admin-Token": "letmein"}).status_code == 200


def test_missing_stripe_key_does_not_mean_free_outside_demo_mode(tmp_path, monkeypatch):
    with make_client(tmp_path, demo_mode=False, seatgeek_client_id="cid") as client:
        provider = client.app.state.services.providers.get("seatgeek")
        monkeypatch.setattr(provider, "fetch", lambda _: PriceSnapshot("Band", None, 150.0))
        assert new_watch(client, SEATGEEK_URL).status_code == 503


@pytest.mark.parametrize(
    "overrides",
    [
        {"demo_mode": True},
        {"demo_mode": False},
        {"demo_mode": False, "stripe_webhook_secret": "whsec_x"},
    ],
)
def test_live_stripe_key_requires_working_delivery(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, stripe_secret_key="sk_live_x", **overrides)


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


def test_chart_leaves_a_gap_for_unknown_prices():
    assert chart([None]) is None
    assert chart([10, None, 12])["path"].count("M") == 2
    assert chart([10], target=5)["target_y"] > chart([10], target=5)["end_y"]
