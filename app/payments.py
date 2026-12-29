"""Hosts pay once per event through Stripe Checkout.

Money between hosts and guests never passes through here, which is what keeps Stripe Connect
and its identity checks out of the picture.
"""

import json
import logging

import stripe

from app.config import Settings
from app.db import Database
from app.models import Event

logger = logging.getLogger("stubsnipe.payments")

# The second event covers bank debits and other methods that settle after checkout closes.
PAID_EVENTS = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}


class PaymentsUnavailable(Exception):
    """Stripe isn't set up properly, or it didn't answer. The message is shown to the host."""


class InvalidWebhook(Exception):
    """The webhook's signature or body is wrong."""


class Payments:
    def __init__(self, settings: Settings, db: Database):
        self._settings = settings
        self._db = db
        self._price_checked = False

    @property
    def simulated(self) -> bool:
        return self._settings.simulated_billing

    def checkout_url(self, event: Event, email: str) -> str:
        """Where to send the host to pay for this event."""
        if self.simulated:
            self._db.activate_event(event.id)
            return self._event_url(event, absolute=False)
        if self._settings.stripe_secret_key is None or not self._settings.stripe_price_id:
            logger.error("STRIPE_SECRET_KEY and STRIPE_PRICE_ID are both needed for checkout")
            raise PaymentsUnavailable("Payments aren't set up on this server.")
        try:
            return self._reusable_url(event) or self._new_checkout(event, email)
        except stripe.StripeError as exc:
            logger.error("Stripe checkout failed: %s", type(exc).__name__)
            raise PaymentsUnavailable("Couldn't reach Stripe. Try again in a minute.") from None

    def confirm(self, event: Event) -> bool:
        """Ask Stripe whether a pending event has been paid for, without waiting for the webhook."""
        if not event.stripe_session_id or self._settings.stripe_secret_key is None:
            return False
        try:
            checkout = stripe.checkout.Session.retrieve(event.stripe_session_id, api_key=self._key)
        except stripe.StripeError as exc:
            logger.error("Could not confirm a checkout: %s", type(exc).__name__)
            return False
        return checkout.payment_status == "paid" and self._db.activate_event(event.id)

    def handle_webhook(self, payload: bytes, signature: str | None) -> None:
        secret = self._settings.stripe_webhook_secret
        if secret is None:
            raise PaymentsUnavailable("STRIPE_WEBHOOK_SECRET isn't set")
        try:
            stripe.Webhook.construct_event(payload, signature or "", secret.get_secret_value())
            notice = json.loads(payload)
        except (ValueError, stripe.SignatureVerificationError):
            raise InvalidWebhook("Invalid webhook signature or payload") from None

        if notice["type"] not in PAID_EVENTS:
            return
        checkout = notice["data"]["object"]
        event_id = (checkout.get("metadata") or {}).get("event_id")
        # "completed" only means the form was finished; the money may still be on its way.
        if not event_id or checkout.get("payment_status") != "paid":
            return
        if self._db.activate_event(event_id):
            logger.info("Event %s is live", event_id)
        else:
            logger.warning("Payment for event %s changed nothing", event_id)

    def _reusable_url(self, event: Event) -> str | None:
        """Reuse the event's earlier checkout so nobody can pay for one event twice."""
        if not event.stripe_session_id:
            return None
        checkout = stripe.checkout.Session.retrieve(event.stripe_session_id, api_key=self._key)
        if checkout.status == "open":
            return checkout.url
        return self._event_url(event) if checkout.status == "complete" else None

    def _new_checkout(self, event: Event, email: str) -> str:
        self._check_price()
        checkout = stripe.checkout.Session.create(
            api_key=self._key,
            mode="payment",
            customer_email=email,
            line_items=[{"price": self._settings.stripe_price_id, "quantity": 1}],
            client_reference_id=event.id,
            metadata={"event_id": event.id},
            success_url=self._event_url(event),
            cancel_url=self._event_url(event),
        )
        self._db.set_checkout(event.id, checkout.id)
        return checkout.url

    def _check_price(self) -> None:
        """Never charge something other than the price shown on the site."""
        if self._price_checked:
            return
        price = stripe.Price.retrieve(self._settings.stripe_price_id, api_key=self._key)
        shown = (self._settings.event_price_cents, "usd", None)
        if (price.unit_amount, price.currency, price.recurring) != shown:
            logger.error("STRIPE_PRICE_ID must be a one-time USD price equal to EVENT_PRICE_CENTS")
            raise PaymentsUnavailable("Payments aren't available right now.")
        self._price_checked = True

    def _event_url(self, event: Event, absolute: bool = True) -> str:
        return f"{self._settings.base_url if absolute else ''}/events/{event.id}"

    @property
    def _key(self) -> str:
        return self._settings.stripe_secret_key.get_secret_value()
