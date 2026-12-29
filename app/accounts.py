"""Who is signed in. There are no passwords: a host proves who they are by opening a single-use
link sent to their email."""

import hashlib
import secrets
from datetime import timedelta

from app.db import Database
from app.models import Account
from app.notifier import Notifier

SESSION_LIFETIME = timedelta(days=30)
LINK_LIFETIME = timedelta(minutes=15)
LINK_COOLDOWN = timedelta(minutes=1)


class Accounts:
    def __init__(self, db: Database, notifier: Notifier):
        self._db = db
        self._notifier = notifier

    def start_session(self, account_id: str) -> str:
        return self._issue("session", account_id, SESSION_LIFETIME)

    def from_session(self, token: str | None) -> Account | None:
        if not token:
            return None
        owner = self._db.token_owner(_hash(token), "session")
        return self._db.account(owner) if owner else None

    def end_session(self, token: str | None) -> None:
        if token:
            self._db.delete_token(_hash(token))

    def send_link(self, account: Account) -> None:
        if self._db.recent_link(account.id, LINK_COOLDOWN):
            return  # stops the form being used to flood someone's inbox
        self._notifier.send_sign_in(account.email, self._issue("link", account.id, LINK_LIFETIME))

    def link_is_valid(self, token: str) -> bool:
        return self._db.token_owner(_hash(token), "link") is not None

    def redeem_link(self, token: str) -> str | None:
        """Swap a link for a session. Works once."""
        owner = self._db.token_owner(_hash(token), "link")
        if owner is None or not self._db.delete_token(_hash(token)):
            return None
        return self.start_session(owner)

    def _issue(self, kind: str, account_id: str, lifetime: timedelta) -> str:
        token = secrets.token_urlsafe(32)
        self._db.add_token(_hash(token), kind, account_id, lifetime)
        return token


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
