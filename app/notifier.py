"""Emails through Resend, or the log when there is no key or in demo mode."""

import base64
import logging
from html import escape

import resend

from app.config import Settings
from app.models import Event, Guest
from app.passes import qr_png

logger = logging.getLogger("latekey.notifier")

QR_CID = "pass-qr"
PAPERS = {"pink": "#FF7AB8", "yellow": "#F4F03A", "orange": "#FF9A3D", "blue": "#7CC8FF"}


class Notifier:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._live = settings.resend_api_key is not None and not settings.demo_mode
        if self._live:
            resend.api_key = settings.resend_api_key.get_secret_value()

    # Each method raises if the send fails, so the caller can retry later.

    def send_pass(self, event: Event, guest: Guest) -> None:
        """Before the reveal. Says where in town, never the address."""
        if guest.status == "confirmed":
            place = f"You're on the list for {event.title}"
        elif event.approval:
            place = f"You've asked to join {event.title}"
        else:
            place = f"You're on the waitlist for {event.title}"
        if guest.status == "confirmed":
            body = (
                f"<p {P}>{escape(event.neighborhood)}. Doors {escape(event.starts)}.</p>"
                f"<p {P}>The address arrives by email {escape(event.reveals)}.</p>"
                f"{_note(event)}{_button(self._pass_url(guest), 'See your pass')}"
            )
        else:
            why = "The host picks who comes." if event.approval else "It's full right now."
            body = (
                f"<p {P}>{why} If they give you a place, we'll email your pass.</p>"
                f"{_button(self._pass_url(guest), 'See where you stand')}"
            )
        key = f"pass/{guest.id}/{guest.pass_requested_at}"
        self._send(guest.email, place, self._flyer(event, place, body), key)

    def send_reveal(self, event: Event, guest: Guest) -> None:
        changed = event.changed_at is not None and guest.created_at < event.changed_at
        subject = f"{'New details' if changed else 'The address'} for {event.title}"
        key = f"reveal/{guest.id}/{guest.pass_requested_at}"
        html = self.render_reveal(event, guest, f"cid:{QR_CID}")
        self._send(guest.email, subject, html, key, qr=qr_png(guest.qr_token))

    def send_message(self, event: Event, guest: Guest) -> None:
        body = (
            f"<p {P}>{escape(event.message).replace(chr(10), '<br>')}</p>"
            f"{_button(self._pass_url(guest), 'Open your pass')}"
        )
        subject = f"From the host of {event.title}"
        key = f"message/{guest.id}/{guest.message_due_at}"
        self._send(guest.email, subject, self._flyer(event, subject, body), key)

    def send_cancelled(self, event: Event, guest: Guest) -> None:
        subject = f"{event.title} is cancelled"
        body = f"<p {P}>It was set for {escape(event.starts)}. Your pass no longer works.</p>"
        self._send(guest.email, subject, self._flyer(event, subject, body), f"cancel/{guest.id}")

    def send_sign_in(self, email: str, token: str) -> None:
        link = f"{self._settings.base_url}/sign-in/{token}"
        name = self._settings.app_name
        body = (
            f"<p {P}>This link works once, for the next 15 minutes.</p>{_button(link, 'Sign in')}"
            f"<p {SMALL}>If you didn't ask for this, you can ignore it.</p>"
        )
        html = self._flyer(None, f"Sign in to {name}", body)
        if not self._live and not self._settings.demo_mode:
            logger.info("[sign-in link not emailed] to=%s link=%s", mask(email), link)
            return
        self._send(email, f"Your sign-in link for {name}", html, f"sign-in/{token[:16]}")

    def render_reveal(self, event: Event, guest: Guest, qr_src: str) -> str:
        how = f"<p {P}>{escape(event.entry_instructions)}</p>" if event.entry_instructions else ""
        changed = event.changed_at is not None and guest.created_at < event.changed_at
        warning = f"<p {P}><b>Something changed. Use this, not the last email.</b></p>"
        body = (
            f"{warning if changed else ''}"
            f'<p style="margin:0 0 14px;padding:14px 16px;background:#0B0B0F;color:#ffffff;'
            f'font-size:21px;line-height:1.35;font-weight:700">{escape(event.secret_address)}</p>'
            f"{how}<p {P}>Doors {escape(event.starts)}.</p>{_note(event)}"
            f'<img src="{qr_src}" width="240" height="240" alt="Your QR pass" '
            f'style="display:block;margin:18px 0 10px;background:#ffffff">'
            f"<p {P}><b>{escape(guest.name)}</b>, show this at the door. It works once, so don't "
            f"share it.</p>{_button(self._pass_url(guest), 'Open your pass')}"
        )
        return self._flyer(event, event.title, body)

    def _pass_url(self, guest: Guest) -> str:
        return f"{self._settings.base_url}/pass/{guest.qr_token}"

    def _flyer(self, event: Event | None, title: str, body: str) -> str:
        paper = PAPERS[event.paper if event else "yellow"]
        return f"""\
<!doctype html>
<html lang="en"><body style="margin:0;background:#0B0B0F">
<div style="background:#0B0B0F;padding:28px 16px;font-family:Helvetica,Arial,sans-serif">
  <div style="max-width:480px;margin:0 auto;padding:28px;background:{paper};color:#0B0B0F">
    <p style="margin:0 0 20px;font-weight:700">{escape(self._settings.app_name)}</p>
    <h1 style="margin:0 0 18px;font-size:34px;line-height:1.05">{escape(title)}</h1>
    {body}
  </div>
</div>
</body></html>"""

    def _send(
        self, to: str, subject: str, html: str, idempotency_key: str, qr: bytes | None = None
    ) -> None:
        if not self._live:
            logger.info("[not emailed] to=%s subject=%r", mask(to), subject)
            return
        message = {
            "from": self._settings.resend_from,
            "to": [to],
            "subject": " ".join(subject.split()),
            "html": html,
        }
        if qr:
            # Attached and shown inline. Mail apps such as Gmail don't show data: images.
            message["attachments"] = [
                {
                    "filename": "pass.png",
                    "content": base64.b64encode(qr).decode(),
                    "content_type": "image/png",
                    "content_id": QR_CID,
                }
            ]
        # If we crash after sending but before recording it, Resend drops the repeat.
        resend.Emails.send(message, {"idempotency_key": idempotency_key})


P = 'style="margin:0 0 12px;font-size:16px;line-height:1.5"'
SMALL = 'style="margin:20px 0 0;font-size:13px;line-height:1.5"'


def _button(link: str, label: str) -> str:
    return (
        f'<a href="{escape(link)}" style="display:inline-block;margin-top:8px;background:#0B0B0F;'
        f'color:#ffffff;padding:14px 24px;font-weight:700;text-decoration:none">{label}</a>'
    )


def _note(event: Event) -> str:
    return f"<p {P}>From the host: {escape(event.payment_note)}</p>" if event.payment_note else ""


def mask(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"
