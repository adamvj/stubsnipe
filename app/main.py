"""FastAPI app: wiring, scheduler lifespan, HTML pages, JSON API and the Stripe webhook."""

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import Settings, configure_logging
from app.db import Database
from app.models import CheckoutResponse, Health, PollSummary, Watch, WatchCreate, WatchDetail
from app.notifier import Notifier
from app.payments import InvalidWebhook, Payments, PaymentsUnavailable
from app.providers import ProviderRegistry, build_registry
from app.providers.base import EventNotFound, ProviderError
from app.providers.mock import DEMO_EVENTS
from app.watcher import Watcher

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
router = APIRouter()


# --- wiring ----------------------------------------------------------------


@dataclass
class Services:
    settings: Settings
    db: Database
    providers: ProviderRegistry
    notifier: Notifier
    payments: Payments
    watcher: Watcher


def build_services(settings: Settings) -> Services:
    db = Database(settings.database_url)
    providers = build_registry(settings)
    notifier = Notifier(settings)
    return Services(
        settings=settings,
        db=db,
        providers=providers,
        notifier=notifier,
        payments=Payments(settings, db),
        watcher=Watcher(db, providers, notifier),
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
                services.watcher.poll_all,
                "interval",
                seconds=settings.poll_interval_seconds,
                max_instances=1,
                coalesce=True,
            )
            scheduler.start()
        yield
        if scheduler.running:
            scheduler.shutdown()
        services.db.close()

    app = FastAPI(title="StubSnipe", lifespan=lifespan)
    app.state.services = services
    app.include_router(router)
    return app


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


def find_watch(watch_id: str, services: ServicesDep) -> Watch:
    watch = services.db.get_watch(watch_id)
    if watch is None:
        raise HTTPException(404, "Watch not found")
    return watch


WatchDep = Annotated[Watch, Depends(find_watch)]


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


# --- pages -----------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def index(request: Request, services: ServicesDep):
    return _render_index(request, services)


@router.get("/watch/{watch_id}", response_class=HTMLResponse)
def watch_page(request: Request, watch_id: str, services: ServicesDep):
    watch = services.db.get_watch(watch_id)
    if watch is None:
        return _render_index(
            request, services, notice="That watch doesn't exist. Start a new one here.", status=404
        )
    snapshots = services.db.snapshots(watch_id)
    demo_event = services.settings.demo_mode and watch.event_provider == "mock"
    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "settings": services.settings,
            "watch": watch,
            "snapshots": snapshots,
            "chart": chart([s.observed_price for s in reversed(snapshots)], watch.target_price),
            "can_simulate": demo_event and watch.status == "active",
            "alert_subject": services.notifier.subject(watch) if watch.triggered_at else None,
            "alert_html": services.notifier.render_html(watch) if watch.triggered_at else None,
        },
    )


@router.get("/demo/checkout/{watch_id}")
def demo_checkout(watch: WatchDep, services: ServicesDep) -> RedirectResponse:
    """Stands in for Stripe's hosted page. Exists only while checkout is simulated."""
    if not services.payments.simulated:
        raise HTTPException(404)
    if services.db.activate(watch.id):
        services.watcher.poll_one(watch.id)
    return RedirectResponse(f"/watch/{watch.id}?activated=1", status_code=303)


# --- API -------------------------------------------------------------------


@router.post("/api/watches", status_code=201)
def create_watch(body: WatchCreate, services: ServicesDep) -> CheckoutResponse:
    url = str(body.event_url)
    resolved = services.providers.resolve(url)
    if resolved is None:
        raise HTTPException(422, "We can't track that link. " + _supported_links(services))
    provider, external_id = resolved
    try:
        event = provider.fetch(external_id)
    except EventNotFound:
        raise HTTPException(404, "We couldn't find that event. Check the link.") from None
    except ProviderError:
        raise HTTPException(502, "The ticket site didn't respond. Try again shortly.") from None

    # Without a price there is nothing to compare, so don't take money for the watch.
    if event.lowest_price is None and not services.payments.simulated:
        raise HTTPException(
            422, "There's no live price for this event, so we can't watch it. You weren't charged."
        )

    watch = services.db.create_watch(
        event_provider=provider.name,
        event_external_id=external_id,
        event_name=event.event_name,
        event_url=url,
        venue=event.venue,
        target_price=round(body.target_price, 2) or 0.01,
        contact_email=body.contact_email,
    )
    return _checkout(watch, services)


@router.post("/api/watches/{watch_id}/checkout")
def resume_checkout(watch: WatchDep, services: ServicesDep) -> CheckoutResponse:
    """Go back to payment for a watch whose checkout was abandoned."""
    if watch.status != "pending_payment":
        raise HTTPException(409, "This watch is already paid for")
    return _checkout(watch, services)


@router.get("/api/watches/{watch_id}")
def watch_detail(watch: WatchDep, services: ServicesDep) -> WatchDetail:
    return WatchDetail(
        **watch.model_dump(include=WatchDetail.model_fields.keys() - {"contact_email"}),
        contact_email=watch.masked_email,
        price_snapshots=services.db.snapshots(watch.id),
    )


@router.post("/webhook/stripe")
async def stripe_webhook(
    request: Request,
    services: ServicesDep,
    background: BackgroundTasks,
    stripe_signature: Annotated[str | None, Header()] = None,
) -> dict[str, bool]:
    payload = await request.body()  # the signature covers the exact bytes
    try:
        activated = await run_in_threadpool(
            services.payments.handle_webhook, payload, stripe_signature
        )
    except InvalidWebhook as exc:
        raise HTTPException(400, str(exc)) from None
    except PaymentsUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    if activated:
        background.add_task(services.watcher.poll_one, activated)
    return {"received": True}


@router.post("/api/admin/poll-now", dependencies=[Depends(require_admin)])
def poll_now(services: ServicesDep) -> PollSummary:
    return services.watcher.poll_all()


@router.post("/api/demo/drop-price/{watch_id}")
def drop_price(watch_id: str, services: ServicesDep) -> PollSummary:
    if not services.settings.demo_mode:
        raise HTTPException(404)
    watch = find_watch(watch_id, services)
    if watch.status != "active":
        raise HTTPException(409, "Only an active watch can be triggered")
    try:
        return services.watcher.simulate_drop(watch)
    except ProviderError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/health")
def health(services: ServicesDep) -> Health:
    return Health(demo_mode=services.settings.demo_mode)


# --- helpers ---------------------------------------------------------------


def _checkout(watch: Watch, services: Services) -> CheckoutResponse:
    try:
        url = services.payments.checkout_url(watch)
    except PaymentsUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    return CheckoutResponse(watch_id=watch.id, checkout_url=url)


def _supported_links(services: Services) -> str:
    settings = services.settings
    options = []
    if settings.demo_mode:
        options.append("pick a demo event")
    if settings.seatgeek_client_id:
        options.append("paste a SeatGeek event page")
    if settings.ticketmaster_api_key:
        options.append("paste a Ticketmaster event page")
    if not options:
        return "No ticket sources are set up on this server."
    text = " or ".join(options)
    return f"{text[0].upper()}{text[1:]}."


def _render_index(
    request: Request, services: Services, notice: str | None = None, status: int = 200
) -> HTMLResponse:
    events = []
    if mock := services.providers.mock:
        for event in DEMO_EVENTS:
            history = mock.history(event)
            events.append(
                {
                    "name": event.name,
                    "venue": event.venue,
                    "url": event.url,
                    "price": history[-1],
                    "suggested_target": round(event.baseline * 0.8),
                    "chart": chart(history),
                }
            )
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "settings": services.settings,
            "events": events,
            "notice": notice,
            "supported_links": _supported_links(services),
        },
        status_code=status,
    )


def chart(prices: list[float | None], target: float | None = None) -> dict | None:
    """Geometry for a step chart in a 100x100 viewBox. Unknown prices leave a gap."""
    known = [p for p in prices if p is not None]
    if not known:
        return None
    bounds = known if target is None else [*known, target]
    low, high = min(bounds), max(bounds)
    pad = (high - low) * 0.15 or 1

    def y(price: float) -> float:
        return round(100 * (high + pad - price) / (high - low + 2 * pad), 2)

    if len(prices) == 1:
        prices = prices * 2  # one reading still deserves a visible line
    path, x, end, drawing = [], 0.0, (0.0, 0.0), False
    for i, price in enumerate(prices):
        x = round(100 * i / (len(prices) - 1), 2)
        if price is None:
            if drawing:
                path.append(f"H{x}")
            drawing = False
            continue
        path.append(f"H{x}V{y(price)}" if drawing else f"M{x} {y(price)}")
        end, drawing = (x, y(price)), True
    return {
        "path": "".join(path),
        "end_x": end[0],
        "end_y": end[1],
        "target_y": None if target is None else y(target),
    }


def money(value: float | None) -> str:
    """$148, $148.50, or a dash for an unknown price."""
    if value is None:
        return "—"
    return f"${value:,.0f}" if value == int(value) else f"${value:,.2f}"


def utc_label(value: str) -> str:
    """Readable UTC time. The browser swaps in local time where JavaScript runs."""
    return datetime.fromisoformat(value).strftime("%b %d, %H:%M:%S UTC")


templates.env.filters["money"] = money
templates.env.filters["utc_label"] = utc_label

app = create_app()
