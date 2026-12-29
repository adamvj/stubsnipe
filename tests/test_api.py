"""HTTP behaviour, end to end against a temporary SQLite database."""

import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Obj

import pytest
import stripe
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.main import create_app, money
from app.models import PublicEvent

WEBHOOK_SECRET = "whsec_test"
ADDRESS = "1400 Hidden Street"
WAY_IN = "Blue door behind the truck"
HOST = "host@gmail.com"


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
    client = TestClient(create_app(settings), follow_redirects=False)
    client.db = client.app.state.services.db
    client.night = client.app.state.services.events
    return client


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
    """Demo off, Stripe test mode on, with every network call stubbed."""
    client = make_client(
        tmp_path,
        demo_mode=False,
        app_base_url="http://testserver",
        stripe_secret_key="sk_test_x",
        stripe_webhook_secret=WEBHOOK_SECRET,
        stripe_price_id="price_1",
        admin_token="letmein",
    )
    client.checkouts = {}
    client.price = Obj(unit_amount=1900, currency="usd", recurring=None)

    def create(**params):
        i = len(client.checkouts)
        checkout = Obj(
            id=f"cs_{i}",
            url=f"https://checkout.stripe.test/{i}",
            status="open",
            payment_status="unpaid",
            params=params,
        )
        client.checkouts[checkout.id] = checkout
        return checkout

    monkeypatch.setattr("stripe.checkout.Session.create", create)
    monkeypatch.setattr("stripe.checkout.Session.retrieve", lambda i, **_: client.checkouts[i])
    monkeypatch.setattr("stripe.Price.retrieve", lambda *_, **__: client.price)
    client.links = []
    notifier = client.app.state.services.notifier
    monkeypatch.setattr(notifier, "send_sign_in", lambda _, token: client.links.append(token))
    with client:
        yield client


def sign_in(client, email=HOST):
    client.cookies.clear()
    client.links.clear()
    client.post("/api/sign-in", json={"email": email})
    client.post(f"/sign-in/{client.links[0]}")


def details(**fields):
    return {
        "title": "Low Ceiling",
        "neighborhood": "East Austin",
        "secret_address": ADDRESS,
        "entry_instructions": WAY_IN,
        "payment_note": "Venmo @lowceiling",
        "event_start_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "capacity": 2,
        **fields,
    }


def new_event(client, **fields):
    response = client.post("/api/events", json=details(**fields))
    assert response.status_code == 201, response.text
    return client.db.event(response.json()["redirect_url"].rsplit("/", 1)[1])


def live_event(client, **fields):
    event = new_event(client, **fields)
    client.db.activate_event(event.id)
    return client.db.event(event.id)


def rsvp(client, event, name="Maya Chen", email="maya@gmail.com"):
    path = f"/api/public/events/{event.slug}/rsvp"
    return client.post(path, json={"name": name, "email": email})


def guest_of(client, event, email="maya@gmail.com"):
    return next(guest for guest in client.db.guests_of(event.id) if guest.email == email)


def webhook(client, event_id, *, secret=WEBHOOK_SECRET, payment_status="paid",
            kind="checkout.session.completed"):  # fmt: skip
    session = {"payment_status": payment_status, "metadata": {"event_id": event_id}}
    payload = json.dumps(
        {"id": "evt_1", "object": "event", "type": kind, "data": {"object": session}}
    )
    now = int(time.time())
    digest = hmac.new(secret.encode(), f"{now}.{payload}".encode(), hashlib.sha256).hexdigest()
    return client.post(
        "/webhook/stripe", content=payload, headers={"Stripe-Signature": f"t={now},v1={digest}"}
    )


# --- demo flow -------------------------------------------------------------


def test_health(demo):
    assert demo.get("/health").json() == {"status": "ok", "demo_mode": True}


def test_full_demo_flow(demo):
    assert "The address comes last" in demo.get("/").text
    page = demo.post("/api/demo/start").json()["redirect_url"]
    event = demo.db.event(page.rsplit("/", 1)[1])
    statuses = [guest.status for guest in demo.db.guests_of(event.id)]
    assert statuses == ["checked_in", "confirmed", "waitlisted"]

    answer = rsvp(demo, event, "Riley Park", "riley@gmail.com").json()
    assert answer["status"] == "waitlisted"
    promote = f"/api/events/{event.id}/waitlist/promote"
    assert "Sam Okafor" in demo.post(promote).json()["message"]
    demo.post(promote)
    own_pass = demo.get(answer["pass_url"]).text
    assert "Confirmed" in own_pass
    assert event.secret_address not in own_pass

    assert demo.post(f"/api/demo/reveal/{event.id}").json()["revealed"] == 1
    assert event.secret_address in demo.get(answer["pass_url"]).text
    assert demo.get(f"/door/{event.id}").status_code == 200

    token = answer["pass_url"].rsplit("/", 1)[1]
    checkin = f"/api/events/{event.id}/checkin"
    first = demo.post(checkin, json={"qr_token": token}).json()
    second = demo.post(checkin, json={"qr_token": token}).json()
    assert (first["result"], first["guest_name"]) == ("valid", "Riley Park")
    assert second["result"] == "already_scanned"
    assert second["checked_in_at"] == first["checked_in_at"]
    assert "Checked in" in demo.get(answer["pass_url"]).text


def test_activating_an_event_in_the_demo_is_simulated(demo):
    demo.post("/api/demo/start")
    event = new_event(demo)
    assert demo.get(f"/e/{event.slug}").status_code == 404  # not live yet
    answer = demo.post(f"/api/events/{event.id}/checkout").json()
    assert answer["redirect_url"] == f"/events/{event.id}"
    assert demo.get(f"/e/{event.slug}").status_code == 200


def test_demo_visitors_get_separate_events(demo):
    first = demo.post("/api/demo/start").json()["redirect_url"]
    demo.cookies.clear()
    second = demo.post("/api/demo/start").json()["redirect_url"]
    assert first != second
    assert demo.get(first).status_code == 404


# --- keeping the secret ----------------------------------------------------


def assert_no_secrets(text):
    for secret in (ADDRESS, WAY_IN, "Venmo", "maya@gmail.com", HOST):
        assert secret not in text


def test_strangers_never_see_the_address(live):
    sign_in(live)
    event = live_event(live, capacity=1)
    rsvp(live, event)
    token = guest_of(live, event).qr_token
    live.cookies.clear()
    for moment in ("before", "after"):
        if moment == "after":
            live.db.reveal_now(event.id)
        for path in (f"/e/{event.slug}", f"/api/public/events/{event.slug}"):
            text = live.get(path).text
            assert "Low Ceiling" in text
            assert_no_secrets(text)
            assert token not in text


def test_the_public_view_lists_its_fields_on_purpose():
    """If this fails, you've changed what strangers can see. Make sure that's intended."""
    assert set(PublicEvent.model_fields) == {
        "slug", "title", "neighborhood", "starts", "event_start_at", "reveal_at", "status",
        "capacity", "spots_left",
    }  # fmt: skip


def test_the_pass_shows_the_address_only_to_confirmed_guests_after_the_reveal(live):
    sign_in(live)
    event = live_event(live, capacity=1)
    rsvp(live, event)
    rsvp(live, event, "Sam", "sam@gmail.com")
    maya, sam = guest_of(live, event), guest_of(live, event, "sam@gmail.com")
    live.cookies.clear()

    early = live.get(f"/pass/{maya.qr_token}").text
    assert ADDRESS not in early
    assert WAY_IN not in early
    assert "Venmo" in early  # confirmed guests see how to pay straight away
    live.db.reveal_now(event.id)
    assert ADDRESS in live.get(f"/pass/{maya.qr_token}").text
    assert_no_secrets(live.get(f"/pass/{sam.qr_token}").text)

    live.post(f"/api/pass/{maya.qr_token}/cancel")
    assert ADDRESS not in live.get(f"/pass/{maya.qr_token}").text


def test_a_cancelled_event_hides_the_address_again(live):
    sign_in(live)
    event = live_event(live)
    rsvp(live, event)
    live.db.reveal_now(event.id)
    live.post(f"/api/events/{event.id}/cancel")
    assert ADDRESS not in live.get(f"/pass/{guest_of(live, event).qr_token}").text


def test_rsvps_never_hand_back_a_pass_outside_the_demo(live):
    sign_in(live)
    event = live_event(live)
    fresh, repeat = rsvp(live, event), rsvp(live, event, "Mallory")
    token = guest_of(live, event).qr_token
    for response in (fresh, repeat):
        assert response.json()["pass_url"] is None
        assert token not in response.text
    assert repeat.json()["status"] == "check_email"
    assert guest_of(live, event).name == "Maya Chen"


def test_qr_codes_are_only_drawn_for_people_with_a_place(live):
    sign_in(live)
    event = live_event(live, capacity=1)
    rsvp(live, event)
    rsvp(live, event, "Sam", "sam@gmail.com")
    good = live.get(f"/api/pass/{guest_of(live, event).qr_token}/qr.png")
    assert good.headers["content-type"] == "image/png"
    assert good.content.startswith(b"\x89PNG")
    waiting = guest_of(live, event, "sam@gmail.com").qr_token
    assert live.get(f"/api/pass/{waiting}/qr.png").status_code == 404
    assert live.get("/api/pass/made-up/qr.png").status_code == 404


# --- hosts -----------------------------------------------------------------


def test_everything_a_host_can_do_needs_a_session(live):
    sign_in(live)
    event = live_event(live)
    live.cookies.clear()
    base = f"/api/events/{event.id}"
    for method, path in [
        ("GET", base),
        ("PUT", base),
        ("GET", f"{base}/door"),
        ("POST", f"{base}/checkout"),
        ("POST", f"{base}/cancel"),
        ("POST", f"{base}/checkin"),
        ("POST", f"{base}/waitlist/promote"),
        ("POST", "/api/events"),
    ]:
        assert live.request(method, path, json=details()).status_code == 401, path
    for page in (f"/events/{event.id}", f"/events/{event.id}/edit", f"/door/{event.id}"):
        assert live.get(page).headers["location"] == "/sign-in"


def test_hosts_cannot_reach_each_others_events(live):
    sign_in(live)
    event = live_event(live)
    rsvp(live, event)
    token = guest_of(live, event).qr_token
    sign_in(live, "rival@gmail.com")
    base = f"/api/events/{event.id}"
    for method, path in [
        ("GET", base),
        ("PUT", base),
        ("GET", f"{base}/door"),
        ("POST", f"{base}/cancel"),
        ("POST", f"{base}/waitlist/promote"),
        ("POST", f"{base}/checkin"),
    ]:
        body = {**details(), "qr_token": token}
        assert live.request(method, path, json=body).status_code == 404, path
    for page in (f"/events/{event.id}", f"/door/{event.id}"):
        response = live.get(page)
        assert response.status_code == 404
        assert_no_secrets(response.text)
    assert guest_of(live, event).status == "confirmed"


def test_an_email_address_alone_does_not_sign_you_in(live):
    response = live.post("/api/sign-in", json={"email": HOST})
    assert "set-cookie" not in response.headers
    live.post("/api/sign-in", json={"email": HOST})
    assert len(live.links) == 1  # asked twice within a minute, emailed once


def test_sign_in_link_needs_a_click_and_works_once(live):
    live.post("/api/sign-in", json={"email": HOST})
    [token] = live.links
    assert live.get(f"/sign-in/{token}").status_code == 200  # a mail scanner opening it
    assert live.post("/api/events", json=details()).status_code == 401
    assert live.post(f"/sign-in/{token}").headers["location"] == "/"
    assert live.post("/api/events", json=details()).status_code == 201
    live.cookies.clear()
    live.post(f"/sign-in/{token}")
    assert live.post("/api/events", json=details()).status_code == 401
    assert live.get(f"/sign-in/{token}").status_code == 410


def test_signing_out_ends_the_session_on_the_server(live):
    sign_in(live)
    cookie = live.cookies["session"]
    live.post("/api/sign-out")
    live.cookies.set("session", cookie)
    assert live.post("/api/events", json=details()).status_code == 401


def test_session_cookie_is_protected(tmp_path):
    with make_client(tmp_path, app_base_url="https://stubsnipe.example") as client:
        header = client.post("/api/demo/start").headers["set-cookie"].lower()
    assert all(flag in header for flag in ("httponly", "secure", "samesite=lax"))


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"title": "  "}, "title"),
        ({"neighborhood": ""}, "neighborhood"),
        ({"secret_address": ""}, "secret_address"),
        ({"capacity": 0}, "capacity"),
        ({"event_start_at": "2020-01-01T22:00"}, "event_start_at"),
        ({"timezone": "Mars/Olympus"}, "timezone"),
        ({"reveal_hours_before": -1}, "reveal_hours_before"),
        ({"paper": "green"}, "paper"),
    ],
)
def test_bad_event_details_name_the_field(live, fields, field):
    sign_in(live)
    response = live.post("/api/events", json=details(**fields))
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][-1] == field


def test_editing_stops_at_the_reveal(live):
    sign_in(live)
    event = live_event(live)
    path = f"/api/events/{event.id}"
    assert live.put(path, json=details(title="New Name")).status_code == 200
    assert live.db.event(event.id).title == "New Name"
    live.db.reveal_now(event.id)
    assert live.put(path, json=details()).status_code == 409
    assert live.get(f"/events/{event.id}/edit").status_code == 303


# --- paying ----------------------------------------------------------------


def test_paying_puts_the_event_live(live):
    sign_in(live)
    event = new_event(live)
    path = f"/api/events/{event.id}/checkout"
    assert live.post(path).json()["redirect_url"] == "https://checkout.stripe.test/0"
    params = live.checkouts["cs_0"].params
    assert params["mode"] == "payment"
    assert params["line_items"] == [{"price": "price_1", "quantity": 1}]
    assert params["metadata"] == {"event_id": event.id}
    assert rsvp(live, event).status_code == 404

    for _ in range(2):  # Stripe sometimes sends an event twice
        assert webhook(live, event.id).status_code == 200
    assert live.db.event(event.id).status == "live"
    assert rsvp(live, event).status_code == 200
    assert live.post(path).status_code == 409


def test_coming_back_from_stripe_does_not_wait_for_the_webhook(live):
    sign_in(live)
    event = new_event(live)
    live.post(f"/api/events/{event.id}/checkout")
    assert "Ready to go up" in live.get(f"/events/{event.id}").text
    live.checkouts["cs_0"].payment_status = "paid"
    assert "Open the door" in live.get(f"/events/{event.id}").text


def test_forged_and_unsettled_payments_do_nothing(live):
    sign_in(live)
    event = new_event(live)
    assert webhook(live, event.id, secret="whsec_wrong").status_code == 400
    assert live.post("/webhook/stripe", content="{}").status_code == 400
    webhook(live, event.id, payment_status="unpaid")
    assert live.db.event(event.id).status == "pending_payment"
    webhook(live, event.id, kind="checkout.session.async_payment_succeeded")
    assert live.db.event(event.id).status == "live"


def test_a_late_payment_cannot_revive_a_cancelled_event(live):
    sign_in(live)
    event = new_event(live)
    live.post(f"/api/events/{event.id}/cancel")
    webhook(live, event.id)
    assert live.db.event(event.id).status == "cancelled"


@pytest.mark.parametrize(
    ("state", "expected", "checkouts"),
    [
        ("open", "https://checkout.stripe.test/0", 1),
        ("complete", "http://testserver/events/{id}", 1),
        ("expired", "https://checkout.stripe.test/1", 2),
    ],
)
def test_nobody_can_pay_twice_for_one_event(live, state, expected, checkouts):
    sign_in(live)
    event = new_event(live)
    path = f"/api/events/{event.id}/checkout"
    live.post(path)
    live.checkouts["cs_0"].status = state
    assert live.post(path).json()["redirect_url"] == expected.format(id=event.id)
    assert len(live.checkouts) == checkouts


@pytest.mark.parametrize(
    "price",
    [
        Obj(unit_amount=9900, currency="usd", recurring=None),
        Obj(unit_amount=1900, currency="usd", recurring=Obj(interval="month")),
    ],
)
def test_checkout_refuses_a_price_that_differs_from_the_site(live, price):
    sign_in(live)
    live.price = price
    event = new_event(live)
    assert live.post(f"/api/events/{event.id}/checkout").status_code == 503
    assert live.checkouts == {}


def test_stripe_trouble_is_explained(live, monkeypatch):
    sign_in(live)
    event = new_event(live)

    def down(**_):
        raise stripe.APIConnectionError("down")

    monkeypatch.setattr("stripe.checkout.Session.create", down)
    response = live.post(f"/api/events/{event.id}/checkout")
    assert response.status_code == 503
    assert "Try again" in response.json()["detail"]


# --- guards ----------------------------------------------------------------


def test_demo_only_routes_are_closed_outside_demo_mode(live):
    assert live.post("/api/demo/start").status_code == 404
    sign_in(live)
    event = live_event(live)
    rsvp(live, event)
    assert live.post(f"/api/demo/reveal/{event.id}").status_code == 404
    assert guest_of(live, event).qr_token not in live.get(f"/door/{event.id}").text


def test_run_now_needs_the_admin_token_outside_demo_mode(live):
    path = "/api/admin/run-now"
    assert live.post(path).status_code == 403
    assert live.post(path, headers={"X-Admin-Token": "no"}).status_code == 403
    assert live.post(path, headers={"X-Admin-Token": "letmein"}).status_code == 200


READY = {
    "demo_mode": False,
    "stripe_webhook_secret": "whsec_x",
    "stripe_price_id": "price_x",
    "resend_api_key": "re_x",
}


@pytest.mark.parametrize(
    "overrides",
    [
        {"demo_mode": True},
        {"stripe_webhook_secret": None},
        {"stripe_price_id": None},
        {"resend_api_key": None},
    ],
)
def test_live_stripe_key_requires_everything_else(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, stripe_secret_key="sk_live_x", **{**READY, **overrides})


def test_live_configuration_is_accepted():
    Settings(_env_file=None, stripe_secret_key="sk_live_x", **READY)


def test_the_job_runs_in_the_background(tmp_path, monkeypatch):
    client = make_client(tmp_path, enable_scheduler=True, job_interval_seconds=5)
    runs = []
    # Patched before startup, which is when the job is registered.
    monkeypatch.setattr(client.night, "run", lambda: runs.append(1))
    with client:
        deadline = time.time() + 8
        while not runs and time.time() < deadline:
            time.sleep(0.1)
    assert runs


# --- pages -----------------------------------------------------------------


def test_every_page_renders_and_loads_nothing_from_other_sites(demo):
    pages = ["/", "/sign-in", "/e/nothing"]
    found = [demo.get(path).text for path in pages]
    event_page = demo.post("/api/demo/start").json()["redirect_url"]
    event = demo.db.event(event_page.rsplit("/", 1)[1])
    pages = ["/", "/events/new", event_page, f"{event_page}/edit", f"/door/{event.id}",
             f"/e/{event.slug}"]  # fmt: skip
    pages += [f"/pass/{guest.qr_token}" for guest in demo.db.guests_of(event.id)]
    found += [demo.get(path).text for path in pages]
    for text in found:
        urls = re.findall(r'<(?:script|link|img)[^>]+(?:href|src)="([^"]+)"', text)
        assert any("site.css?v=" in url for url in urls)
        for url in urls:
            assert url.startswith(("/static/", "/api/pass/", "data:"))
            if url.startswith("/"):
                assert demo.get(url).status_code == 200


def test_app_name_is_one_setting(tmp_path):
    with make_client(tmp_path, app_name="DoorDrop") as client:
        page = client.get("/").text
        page += client.get(client.post("/api/demo/start").json()["redirect_url"]).text
    assert "DoorDrop" in page
    assert "StubSnipe" not in page


def test_money():
    assert (money(1900), money(1250)) == ("$19", "$12.50")
