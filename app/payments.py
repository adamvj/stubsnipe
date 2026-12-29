"""Stripe Checkout sessions and webhook handling."""

import json
import logging

import stripe

from app.config import Settings
from app.db import Database
from app.models import Watch

logger = logging.getLogger("stubsnipe.payments")

# The second event covers bank debits and other methods that settle after checkout closes.
PAID_EVENTS = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}


class PaymentsUnavailable(Exception):
    """Stripe isn't configured, or it rejected the request."""


class InvalidWebhook(Exception):
    """The webhook's signature or body is wrong."""


class Payments:
    def __init__(self, settings: Settings, db: Database):
        self._settings = settings
        self._db = db

    @property
    def simulated(self) -> bool:
        return self._settings.simulated_checkout

    def checkout_url(self, watch: Watch) -> str:
        """Where to send the user to pay for this watch."""
        if self.simulated:
            return f"/demo/checkout/{watch.id}"
        if self._settings.stripe_secret_key is None:
            raise PaymentsUnavailable("Payments aren't set up on this server")
        try:
            return self._reusable_url(watch) or self._new_session_url(watch)
        except stripe.StripeError as exc:
            logger.error("Stripe checkout failed: %s", type(exc).__name__)
            raise PaymentsUnavailable("Couldn't reach Stripe. Try again in a minute.") from None

    def _reusable_url(self, watch: Watch) -> str | None:
        """Reuse the watch's earlier session so nobody can pay for the same watch twice."""
        if not watch.stripe_session_id:
            return None
        session = stripe.checkout.Session.retrieve(watch.stripe_session_id, api_key=self._key)
        if session.status == "open":
            return session.url
        if session.status == "complete":
            return self._watch_url(watch, "activated=1")
        return None  # expired

    def _new_session_url(self, watch: Watch) -> str:
        session = stripe.checkout.Session.create(
            api_key=self._key,
            mode="payment",
            customer_email=watch.contact_email,
            client_reference_id=watch.id,
            metadata={"watch_id": watch.id},
            line_items=[
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": self._settings.watch_price_cents,
                        "product_data": {"name": f"Flight watch: {watch.route}, {watch.dates}"},
                    },
                }
            ],
            success_url=self._watch_url(watch, "activated=1"),
            cancel_url=self._watch_url(watch, "cancelled=1"),
        )
        self._db.set_checkout_session(watch.id, session.id)
        return session.url

    def handle_webhook(self, payload: bytes, signature: str | None) -> str | None:
        """Verify the event and activate its watch. Returns the id only if it just activated."""
        secret = self._settings.stripe_webhook_secret
        if secret is None:
            raise PaymentsUnavailable("STRIPE_WEBHOOK_SECRET isn't set")
        try:
            stripe.Webhook.construct_event(payload, signature or "", secret.get_secret_value())
            event = json.loads(payload)
        except (ValueError, stripe.SignatureVerificationError):
            raise InvalidWebhook("Invalid webhook signature or payload") from None

        if event.get("type") not in PAID_EVENTS:
            return None
        session = event["data"]["object"]
        watch_id = (session.get("metadata") or {}).get("watch_id")
        # "completed" only means the form was finished; the money may still be on its way.
        if not watch_id or session.get("payment_status") != "paid":
            return None
        if not self._db.activate(watch_id):
            logger.info("Webhook for watch %s changed nothing (replay or unknown id)", watch_id)
            return None
        logger.info("Watch %s activated", watch_id)
        return watch_id

    @property
    def _key(self) -> str:
        return self._settings.stripe_secret_key.get_secret_value()

    def _watch_url(self, watch: Watch, query: str) -> str:
        return f"{self._settings.base_url}/watch/{watch.id}?{query}"
