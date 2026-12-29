"""Alert emails through Resend, or the log when there is no key or in demo mode."""

import logging
from html import escape

import resend

from app.config import Settings
from app.models import Watch

logger = logging.getLogger("stubsnipe.notifier")


class Notifier:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._live = settings.resend_api_key is not None and not settings.demo_mode
        if self._live:
            resend.api_key = settings.resend_api_key.get_secret_value()

    def send_flight_alert(self, watch: Watch) -> None:
        """Deliver the alert, or raise so the watcher can retry on the next cycle."""
        subject = self.subject(watch)
        if not self._live:
            logger.info(
                "[alert not emailed] to=%s subject=%r flight=%r",
                watch.masked_email,
                subject,
                watch.matched_flight_summary,
            )
            return
        resend.Emails.send(
            {
                "from": self._settings.resend_from,
                "to": [watch.contact_email],
                "subject": subject,
                "html": self.render_html(watch),
            },
            # If we crash after sending but before recording it, Resend drops the repeat.
            {"idempotency_key": f"flight-alert/{watch.id}"},
        )
        logger.info("Alert emailed for watch %s", watch.id)

    @staticmethod
    def subject(watch: Watch) -> str:
        return f"{watch.route}, {watch.dates}: ${watch.last_seen_price:,.2f}"

    def render_html(self, watch: Watch) -> str:
        link = watch.booking_url or f"{self._settings.base_url}/watch/{watch.id}"
        label = "See this flight" if watch.booking_url else "View your watch"
        rules = f"Your rules: {', '.join(watch.rules.labels)}." if watch.rules.labels else ""
        return f"""\
<!doctype html>
<html lang="en"><body style="margin:0;background:#BFE0F2">
<div style="background:#BFE0F2;color:#1B1464;padding:28px 16px;\
font-family:Helvetica,Arial,sans-serif">
  <div style="max-width:520px;margin:0 auto;background:#ffffff">
    <div style="height:9px;background:#D6246E"></div>
    <div style="height:9px;background:#FF6A2B"></div>
    <div style="height:9px;background:#FFB400"></div>
    <div style="padding:28px">
      <p style="margin:0 0 20px;font-weight:700">{escape(self._settings.app_name)}</p>
      <h1 style="margin:0;font-size:24px;line-height:1.25">{escape(watch.route)}, \
{escape(watch.dates)}</h1>
      <p style="margin:14px 0 2px;font-size:52px;line-height:1.1;font-weight:800">\
${watch.last_seen_price:,.2f}</p>
      <p style="margin:0 0 18px;color:#514B8A">Total for one adult. Your limit was \
${watch.max_price:,.2f}.</p>
      <p style="margin:0 0 8px;line-height:1.5;font-weight:700">\
{escape(watch.matched_flight_summary or "")}</p>
      <p style="margin:0 0 24px;color:#514B8A">{escape(rules)}</p>
      <a href="{escape(link)}" style="display:inline-block;background:#FF6A2B;color:#1B1464;\
padding:14px 26px;font-weight:700;text-decoration:none;border-radius:99px">{label}</a>
      <p style="margin:24px 0 0;font-size:13px;line-height:1.5;color:#514B8A">Fares change \
quickly, so this one may already be gone. Check the price and bag allowance with the airline \
before you pay. This watch is finished and won't email you again.</p>
    </div>
  </div>
</div>
</body></html>"""
