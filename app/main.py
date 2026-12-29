"""FastAPI app: wiring, scheduler lifespan, HTML pages, JSON API and the Stripe webhook."""

import hashlib
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import Settings, configure_logging
from app.db import Database
from app.models import (
    CheckoutResponse,
    Health,
    PollSummary,
    Watch,
    WatchCreate,
    WatchDetail,
)
from app.notifier import Notifier
from app.payments import InvalidWebhook, Payments, PaymentsUnavailable
from app.providers import build_provider
from app.providers.base import (
    FlightProvider,
    ProviderError,
    RouteNotFound,
    cheapest_match,
    clock,
    hour_label,
)
from app.providers.mock import DEMO_ROUTES, MockProvider
from app.watcher import Watcher

APP_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=APP_DIR / "templates")
router = APIRouter()


# --- wiring ----------------------------------------------------------------


@dataclass
class Services:
    settings: Settings
    db: Database
    provider: FlightProvider | None
    notifier: Notifier
    payments: Payments
    watcher: Watcher


def build_services(settings: Settings) -> Services:
    db = Database(settings.database_url)
    provider = build_provider(settings)
    notifier = Notifier(settings)
    return Services(
        settings=settings,
        db=db,
        provider=provider,
        notifier=notifier,
        payments=Payments(settings, db),
        watcher=Watcher(db, provider, notifier),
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
                seconds=settings.poll_seconds,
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
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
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
    # The latest check decides what's true now. A failed search tells us nothing new.
    latest = next((s for s in snapshots if s.status != "error"), None)
    price_now = latest.observed_price if latest else None
    if watch.status == "triggered":
        price_now = watch.last_seen_price  # the price the alert was sent for
    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "settings": services.settings,
            "watch": watch,
            "snapshots": snapshots,
            "chart": chart([s.observed_price for s in reversed(snapshots)], watch.max_price),
            "price_now": price_now,
            "can_simulate": services.settings.demo_mode and watch.status == "active",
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
    provider = services.provider
    if provider is None:
        raise HTTPException(503, "Flight search isn't set up on this server")
    try:
        offers = provider.search(body.query)
    except RouteNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except ProviderError:
        raise HTTPException(502, "Flight search didn't respond. Try again shortly.") from None

    # "Nothing fits yet" is what a watch is for. "No flights at all" is a watch that can't work.
    if not offers:
        raise HTTPException(
            422, "No flights are on sale for that route and date, so you weren't charged."
        )

    watch = services.db.create_watch(
        provider=provider.name,
        **asdict(body.query),
        **body.model_dump(
            include={
                "nonstop_only",
                "include_carry_on",
                "earliest_depart_hour",
                "latest_depart_hour",
                "contact_email",
            }
        ),
        max_price=round(body.max_price, 2) or 0.01,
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


def _render_index(
    request: Request, services: Services, notice: str | None = None, status: int = 200
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "settings": services.settings,
            "presets": _presets(services.provider),
            "notice": notice,
            "today": datetime.now(UTC).date().isoformat(),
        },
        status_code=status,
    )


def _presets(provider: FlightProvider | None) -> list[dict]:
    """The example routes behind the landing page's windows. Always simulated flights."""
    mock = provider if isinstance(provider, MockProvider) else MockProvider()
    presets = []
    for route in DEMO_ROUTES:
        query = route.preset(datetime.now(UTC).date())
        offers = sorted(mock.search(query), key=lambda offer: offer.legs[0].departs_at)
        best = cheapest_match(offers, route.rules).lowest_price
        presets.append(
            {
                "cities": route.cities,
                "flights": [
                    {
                        "price": offer.price,
                        "time": clock(offer.legs[0].departs_at),
                        "minutes": offer.legs[0].departs_at.hour * 60
                        + offer.legs[0].departs_at.minute,
                        "stops": max(leg.stops for leg in offer.legs),
                        "carry_on": offer.carry_on,
                    }
                    for offer in offers
                ],
                "form": {**asdict(query), **asdict(route.rules), "max_price": round(best * 0.82)},
            }
        )
    return presets


def chart(prices: list[float | None], limit: float) -> dict | None:
    """Geometry for the flight path, in a 100x100 viewBox. Unknown prices leave a gap."""
    known = [p for p in prices if p is not None]
    if not known:
        return None
    low, high = min(*known, limit), max(*known, limit)
    span = (high - low) or high * 0.1
    # Extra room at the bottom keeps the "within your limit" strip visible.
    top, bottom = high + 0.35 * span, low - 0.5 * span

    def y(price: float) -> float:
        return round(100 * (top - price) / (top - bottom), 2)

    if len(prices) == 1:
        prices = prices * 2  # one reading still deserves a visible line
    path, end, drawing = [], (0.0, 0.0), False
    for i, price in enumerate(prices):
        if price is None:
            drawing = False
            continue
        end = (round(100 * i / (len(prices) - 1), 2), y(price))
        path.append(f"{'L' if drawing else 'M'}{end[0]} {end[1]}")
        drawing = True
    return {"path": "".join(path), "end_x": end[0], "end_y": end[1], "target_y": y(limit)}


def money(value: float | None) -> str:
    """$148, $148.50, or a dash for an unknown price."""
    if value is None:
        return "—"
    return f"${value:,.0f}" if value == int(value) else f"${value:,.2f}"


def interval_label(seconds: int) -> str:
    """every minute, every 15 minutes, every 45 seconds."""
    count, unit = (seconds // 60, "minute") if seconds % 60 == 0 else (seconds, "second")
    return f"every {unit}" if count == 1 else f"every {count} {unit}s"


def utc_label(value: str) -> str:
    """Readable UTC time. The browser swaps in local time where JavaScript runs."""
    return datetime.fromisoformat(value).strftime("%b %d, %H:%M:%S UTC")


def asset(name: str) -> str:
    """URL of a static file, stamped with its contents so a new deploy is never cached stale."""
    digest = hashlib.sha256((APP_DIR / "static" / name).read_bytes()).hexdigest()[:10]
    return f"/static/{name}?v={digest}"


templates.env.globals["asset"] = asset
templates.env.filters["money"] = money
templates.env.filters["utc_label"] = utc_label
templates.env.filters["hour_label"] = hour_label
templates.env.filters["interval"] = interval_label

app = create_app()
