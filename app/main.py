"""FastAPI app: wiring, the scheduled job, HTML pages, JSON API and the Stripe webhook."""

import hashlib
import hmac
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.accounts import SESSION_LIFETIME, Accounts
from app.config import Settings, configure_logging
from app.db import Database
from app.events import Events
from app.models import (
    Account,
    CheckinRequest,
    CheckinResponse,
    DoorList,
    EmailRequest,
    Event,
    EventForm,
    Guest,
    Health,
    HostEvent,
    JobSummary,
    NextStep,
    PublicEvent,
    RsvpRequest,
    RsvpResponse,
)
from app.notifier import Notifier
from app.passes import qr_data_uri, qr_png
from app.payments import InvalidWebhook, Payments, PaymentsUnavailable

APP_DIR = Path(__file__).parent
COOKIE = "session"
TIMEZONES = {
    "America/New_York": "Eastern",
    "America/Chicago": "Central",
    "America/Denver": "Mountain",
    "America/Phoenix": "Arizona",
    "America/Los_Angeles": "Pacific",
    "America/Anchorage": "Alaska",
    "Pacific/Honolulu": "Hawaii",
    "America/Toronto": "Toronto",
    "America/Mexico_City": "Mexico City",
    "Europe/London": "London",
    "Europe/Berlin": "Berlin",
}

templates = Jinja2Templates(directory=APP_DIR / "templates")
router = APIRouter()


# --- wiring ----------------------------------------------------------------


@dataclass
class Services:
    settings: Settings
    db: Database
    notifier: Notifier
    accounts: Accounts
    payments: Payments
    events: Events


def build_services(settings: Settings) -> Services:
    db = Database(settings.database_url)
    notifier = Notifier(settings)
    return Services(
        settings=settings,
        db=db,
        notifier=notifier,
        accounts=Accounts(db, notifier),
        payments=Payments(settings, db),
        events=Events(db, notifier),
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings)
    services = build_services(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        services.db.init_schema()
        scheduler = BackgroundScheduler(timezone=UTC)
        if settings.enable_scheduler:
            scheduler.add_job(
                services.events.run,
                "interval",
                seconds=settings.job_interval_seconds,
                max_instances=1,
                coalesce=True,
            )
            scheduler.start()
        yield
        if scheduler.running:
            scheduler.shutdown()
        services.db.close()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.state.services = services
    app.middleware("http")(_headers)
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
    return app


async def _headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    # Passes and sign-in links are secrets in a URL, so never hand one to another site.
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# --- who is asking ---------------------------------------------------------


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


def current_host(request: Request, services: ServicesDep) -> Account | None:
    return services.accounts.from_session(request.cookies.get(COOKIE))


VisitorDep = Annotated[Account | None, Depends(current_host)]


def require_host(visitor: VisitorDep) -> Account:
    if visitor is None:
        raise HTTPException(401, "Sign in first.")
    return visitor


HostDep = Annotated[Account, Depends(require_host)]


def own_event(event_id: str, services: ServicesDep, host: HostDep) -> Event:
    """Someone else's event looks exactly like one that doesn't exist."""
    event = services.db.event(event_id)
    if event is None or event.account_id != host.id:
        raise HTTPException(404, "Event not found")
    return event


def public_event(slug: str, services: ServicesDep) -> Event:
    """An event strangers may see: anything the host has put live, even if it's now over."""
    event = services.db.event_by_slug(slug)
    if event is None or event.status == "pending_payment":
        raise HTTPException(404, "Event not found")
    return event


def pass_holder(qr_token: str, services: ServicesDep) -> Guest:
    guest = services.db.guest_by_token(qr_token)
    if guest is None:
        raise HTTPException(404, "Pass not found")
    return guest


OwnEventDep = Annotated[Event, Depends(own_event)]
PublicEventDep = Annotated[Event, Depends(public_event)]
PassDep = Annotated[Guest, Depends(pass_holder)]


def require_admin(
    services: ServicesDep, x_admin_token: Annotated[str | None, Header()] = None
) -> None:
    """Open in demo mode. Otherwise needs X-Admin-Token, and stays shut if none is configured."""
    if services.settings.demo_mode:
        return
    expected = services.settings.admin_token
    if expected is None or not hmac.compare_digest(
        (x_admin_token or "").encode(), expected.get_secret_value().encode()
    ):
        raise HTTPException(403, "Admin token required")


def _start_session(response: Response, services: Services, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        samesite="lax",  # also stops other sites submitting requests as this host
        secure=services.settings.base_url.startswith("https://"),
    )


# --- pages -----------------------------------------------------------------


def _page(request: Request, name: str, services: Services, status: int = 200, **context):
    context |= {"settings": services.settings, "timezones": TIMEZONES}
    return templates.TemplateResponse(request, name, context, status_code=status)


def _host_event(request: Request, event_id: str, services: Services, visitor: Account | None):
    """The host's own event, or the page to show instead."""
    if visitor is None:
        return None, RedirectResponse("/sign-in", status_code=303)
    event = services.db.event(event_id)
    if event is None or event.account_id != visitor.id:
        return None, _page(request, "missing.html", services, status=404)
    return event, None


@router.get("/", response_class=HTMLResponse)
def home(request: Request, services: ServicesDep, visitor: VisitorDep):
    if visitor is None:
        return _page(request, "index.html", services)
    mine = services.db.events_of(visitor.id)
    counts = {event.id: services.db.headcount(event.id) for event in mine}
    return _page(request, "dashboard.html", services, host=visitor, events=mine, counts=counts)


@router.get("/events/new", response_class=HTMLResponse)
def new_event_page(request: Request, services: ServicesDep, visitor: VisitorDep):
    if visitor is None:
        return RedirectResponse("/sign-in", status_code=303)
    return _page(request, "event_form.html", services, event=None)


@router.get("/events/{event_id}", response_class=HTMLResponse)
def event_page(request: Request, event_id: str, services: ServicesDep, visitor: VisitorDep):
    event, instead = _host_event(request, event_id, services, visitor)
    if instead:
        return instead
    if event.status == "pending_payment" and services.payments.confirm(event):
        event = services.db.event(event.id)  # just back from Stripe, ahead of the webhook
    guests = services.db.guests_of(event.id)
    sample = next((guest for guest in guests if guest.is_in), None)
    preview = services.settings.demo_mode and event.is_revealed and sample
    return _page(
        request,
        "event.html",
        services,
        event=event,
        guests=guests,
        count=services.db.headcount(event.id),
        email_preview=services.notifier.render_reveal(event, sample, qr_data_uri(sample.qr_token))
        if preview
        else None,
    )


@router.get("/events/{event_id}/edit", response_class=HTMLResponse)
def edit_event_page(request: Request, event_id: str, services: ServicesDep, visitor: VisitorDep):
    event, instead = _host_event(request, event_id, services, visitor)
    if instead:
        return instead
    if event.is_revealed or event.status not in ("pending_payment", "live"):
        return RedirectResponse(f"/events/{event.id}", status_code=303)
    return _page(request, "event_form.html", services, event=event)


@router.get("/door/{event_id}", response_class=HTMLResponse)
def door_page(request: Request, event_id: str, services: ServicesDep, visitor: VisitorDep):
    event, instead = _host_event(request, event_id, services, visitor)
    if instead:
        return instead
    demo = services.settings.demo_mode
    return _page(
        request,
        "door.html",
        services,
        event=event,
        door=services.events.door_list(event),
        # Real tokens, so the demo can scan without a second device. Never outside demo mode.
        demo_passes=[g for g in services.db.guests_of(event.id)][:6] if demo else [],
    )


@router.get("/e/{slug}", response_class=HTMLResponse)
def public_event_page(request: Request, slug: str, services: ServicesDep):
    event = services.db.event_by_slug(slug)
    if event is None or event.status == "pending_payment":
        return _page(request, "missing.html", services, status=404)
    # The template gets the public view and nothing else, so it can't show a secret by mistake.
    view = services.events.public_view(event)
    closed = event.status != "live" or event.is_over
    return _page(
        request, "event_public.html", services, event=view, paper=event.paper, closed=closed
    )


@router.get("/pass/{qr_token}", response_class=HTMLResponse)
def pass_page(request: Request, qr_token: str, services: ServicesDep):
    guest = services.db.guest_by_token(qr_token)
    if guest is None:
        return _page(request, "missing.html", services, status=404)
    event = services.db.event(guest.event_id)
    address = {"where": event.secret_address, "how": event.entry_instructions}
    return _page(
        request,
        "pass.html",
        services,
        guest=guest,
        event=services.events.public_view(event),
        paper=event.paper,
        reveals=event.reveals,
        payment_note=event.payment_note if guest.is_in else None,
        address=address if event.is_revealed and guest.is_in else None,
    )


@router.get("/sign-in", response_class=HTMLResponse)
def sign_in_page(request: Request, services: ServicesDep):
    return _page(request, "signin.html", services, token=None)


@router.get("/sign-in/{token}", response_class=HTMLResponse)
def sign_in_link(request: Request, token: str, services: ServicesDep):
    """Shows a button instead of signing in, because mail scanners open links by themselves."""
    valid = services.accounts.link_is_valid(token)
    status = 200 if valid else 410
    token = token if valid else None
    return _page(request, "signin.html", services, status=status, token=token, expired=not valid)


@router.post("/sign-in/{token}")
def redeem_sign_in_link(token: str, services: ServicesDep) -> RedirectResponse:
    session = services.accounts.redeem_link(token)
    if session is None:
        return RedirectResponse(f"/sign-in/{token}", status_code=303)
    response = RedirectResponse("/", status_code=303)
    _start_session(response, services, session)
    return response


# --- host API --------------------------------------------------------------


@router.post("/api/sign-in")
def request_sign_in(body: EmailRequest, services: ServicesDep) -> NextStep:
    """An email address alone never signs anyone in. It only gets a link sent to it."""
    if services.settings.demo_mode:
        raise HTTPException(409, "The demo has no sign-in. Open it from the home page.")
    services.accounts.send_link(services.db.get_or_create_account(body.email))
    return NextStep(message="Check your email for a sign-in link. It lasts 15 minutes.")


@router.post("/api/sign-out")
def sign_out(request: Request, services: ServicesDep, response: Response) -> NextStep:
    services.accounts.end_session(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE)
    return NextStep(redirect_url="/")


@router.post("/api/events", status_code=201)
def create_event(body: EventForm, host: HostDep, services: ServicesDep) -> NextStep:
    event = services.events.create(host.id, body)
    return NextStep(redirect_url=f"/events/{event.id}")


@router.get("/api/events/{event_id}")
def host_event(event: OwnEventDep, services: ServicesDep) -> HostEvent:
    fields = event.model_dump(include=HostEvent.model_fields.keys())
    return HostEvent(**fields, headcount=services.db.headcount(event.id))


@router.put("/api/events/{event_id}")
def edit_event(
    body: EventForm, event: OwnEventDep, services: ServicesDep, background: BackgroundTasks
) -> NextStep:
    if not services.events.edit(event, body):
        raise HTTPException(409, "The address is already out, so this event can't be changed.")
    background.add_task(services.events.send_due)
    return NextStep(redirect_url=f"/events/{event.id}")


@router.post("/api/events/{event_id}/checkout")
def checkout(event: OwnEventDep, host: HostDep, services: ServicesDep) -> NextStep:
    if event.status != "pending_payment":
        raise HTTPException(409, "This event is already paid for.")
    if datetime.fromisoformat(event.event_start_at) < datetime.now(UTC):
        raise HTTPException(409, "This event's date has passed. Change it before you pay.")
    try:
        return NextStep(redirect_url=services.payments.checkout_url(event, host.email))
    except PaymentsUnavailable as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/api/events/{event_id}/cancel")
def cancel_event(
    event: OwnEventDep, services: ServicesDep, background: BackgroundTasks
) -> NextStep:
    if not services.db.cancel_event(event.id):
        raise HTTPException(409, "This event has already ended.")
    background.add_task(services.events.send_due)
    return NextStep(redirect_url=f"/events/{event.id}")


@router.post("/api/events/{event_id}/waitlist/promote")
def promote_waitlist(
    event: OwnEventDep, services: ServicesDep, background: BackgroundTasks
) -> NextStep:
    if event.status != "live":
        raise HTTPException(409, "This event isn't live.")
    guest = services.db.promote_next(event.id)
    if guest is None:
        raise HTTPException(409, "Nobody is waiting.")
    background.add_task(services.events.send_due)
    return NextStep(message=f"{guest.name} is in. Their pass is on its way.")


@router.get("/api/events/{event_id}/door")
def door_list(event: OwnEventDep, services: ServicesDep) -> DoorList:
    return services.events.door_list(event)


@router.post("/api/events/{event_id}/checkin")
def check_in(body: CheckinRequest, event: OwnEventDep, services: ServicesDep) -> CheckinResponse:
    if event.status != "live":
        raise HTTPException(409, "This event isn't live.")
    return services.events.check_in(event, body)


# --- guest API -------------------------------------------------------------


@router.get("/api/public/events/{slug}")
def public_event_detail(event: PublicEventDep, services: ServicesDep) -> PublicEvent:
    return services.events.public_view(event)


@router.post("/api/public/events/{slug}/rsvp")
def rsvp(
    body: RsvpRequest, event: PublicEventDep, services: ServicesDep, background: BackgroundTasks
) -> RsvpResponse:
    """Passes go to the inbox, never back to the browser. Otherwise a made-up address would be
    enough to get one, and typing a friend's would hand over theirs."""
    outcome = services.events.rsvp(event, body.name, body.email)
    if outcome is None:
        raise HTTPException(409, "This event isn't taking RSVPs.")
    background.add_task(services.events.send_due)
    guest, is_new = outcome
    if not is_new:
        return RsvpResponse(
            status="check_email",
            message="That email is already on the list, so we've sent the pass there again.",
        )
    if guest.status == "confirmed":
        message = f"You're on the list. We've sent your pass to {guest.email}."
    else:
        message = f"It's full, so you're on the waitlist. We'll write to {guest.email}."
    demo = services.settings.demo_mode
    return RsvpResponse(
        status=guest.status,
        message=message,
        pass_url=f"/pass/{guest.qr_token}" if demo else None,
    )


@router.get("/api/pass/{qr_token}/qr.png")
def pass_qr(guest: PassDep) -> Response:
    if not guest.is_in:
        raise HTTPException(404, "This guest doesn't have a pass yet.")
    return Response(qr_png(guest.qr_token), media_type="image/png")


@router.post("/api/pass/{qr_token}/cancel")
def give_up_place(guest: PassDep, services: ServicesDep) -> NextStep:
    if not services.db.cancel_guest(guest.id):
        raise HTTPException(409, "This pass can't be cancelled.")
    return NextStep(redirect_url=f"/pass/{guest.qr_token}")


# --- demo ------------------------------------------------------------------


@router.post("/api/demo/start")
def start_demo(services: ServicesDep, response: Response) -> NextStep:
    """Every visitor gets their own host account and event, so they can't disturb each other."""
    if not services.settings.demo_mode:
        raise HTTPException(404)
    host = services.db.get_or_create_account(f"demo-{secrets.token_hex(8)}@demo.invalid")
    event = services.events.seed_demo(host.id)
    _start_session(response, services, services.accounts.start_session(host.id))
    return NextStep(redirect_url=f"/events/{event.id}")


@router.post("/api/demo/reveal/{event_id}")
def reveal_now(event_id: str, services: ServicesDep, visitor: VisitorDep) -> JobSummary:
    if not services.settings.demo_mode:
        raise HTTPException(404)
    event = own_event(event_id, services, require_host(visitor))
    if not services.db.reveal_now(event.id):
        raise HTTPException(409, "The address is already out.")
    return services.events.run()


# --- operations ------------------------------------------------------------


@router.post("/webhook/stripe")
async def stripe_webhook(
    request: Request,
    services: ServicesDep,
    stripe_signature: Annotated[str | None, Header()] = None,
) -> dict[str, bool]:
    payload = await request.body()  # the signature covers the exact bytes
    try:
        await run_in_threadpool(services.payments.handle_webhook, payload, stripe_signature)
    except InvalidWebhook as exc:
        raise HTTPException(400, str(exc)) from None
    except PaymentsUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    return {"received": True}


@router.post("/api/admin/run-now", dependencies=[Depends(require_admin)])
def run_now(services: ServicesDep) -> JobSummary:
    return services.events.run()


@router.get("/health")
def health(services: ServicesDep) -> Health:
    return Health(demo_mode=services.settings.demo_mode)


# --- template helpers ------------------------------------------------------


def money(cents: int) -> str:
    return f"${cents // 100}" if cents % 100 == 0 else f"${cents / 100:.2f}"


def asset(name: str) -> str:
    """URL of a static file, stamped with its contents so a new deploy is never cached stale."""
    digest = hashlib.sha256((APP_DIR / "static" / name).read_bytes()).hexdigest()[:10]
    return f"/static/{name}?v={digest}"


templates.env.globals["asset"] = asset
templates.env.filters["money"] = money

app = create_app()
