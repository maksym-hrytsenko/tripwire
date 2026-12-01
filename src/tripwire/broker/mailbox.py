"""Broker reports from a dedicated mailbox: the bot reads it over IMAP and stages the attachments for import.

A separate address for broker reports only (Trading 212 sends statements and CSV exports by e-mail); the bot
logs in with an app password (IMAP_PASSWORD in .env, never the main password), looks at unread letters from the
allowed senders (IMAP_SENDERS, domains or addresses), and passes every CSV/PDF attachment to the same two-step
import as a file sent in Telegram: a preview with "✅ Записати" / "✖️ Скасувати", nothing is written before the
owner confirms. A letter is marked as read only after its attachments were staged, so a failure retries it.
Letters from other senders are left untouched (unread).
"""

from __future__ import annotations

import email
import imaplib
import logging
from dataclasses import dataclass
from email.message import Message
from email.policy import default as default_policy
from email.utils import parseaddr

log = logging.getLogger(__name__)

EXTENSIONS = (".csv", ".pdf")
MAX_BYTES = 10_000_000


@dataclass
class Report:
    uid: str
    sender: str
    subject: str
    name: str
    data: bytes


def allowed(sender: str, senders: list[str]) -> bool:
    address = parseaddr(sender)[1].lower()
    for rule in senders:
        rule = rule.strip().lower()
        if rule and (address == rule or address.endswith("@" + rule) or address.endswith("." + rule)):
            return True
    return False


def attachments(message: Message) -> list[tuple[str, bytes]]:
    out = []
    for part in message.walk():
        name = part.get_filename() or ""
        if name.lower().endswith(EXTENSIONS):
            data = part.get_payload(decode=True) or b""
            if 0 < len(data) <= MAX_BYTES:
                out.append((name, data))
    return out


class Mailbox:
    def __init__(self, host: str, user: str, password: str, *, folder: str = "INBOX", senders: list[str],
                 port: int = 993, connect=imaplib.IMAP4_SSL):
        self.host, self.user, self.password, self.port = host, user, password, port
        self.folder = folder
        self.senders = senders
        self._connect = connect

    def fetch(self) -> list[Report]:
        """Unread letters of allowed senders with CSV/PDF attachments (not marked as read yet)."""
        conn = self._connect(self.host, self.port)
        try:
            conn.login(self.user, self.password)
            conn.select(self.folder)
            status, data = conn.uid("SEARCH", None, "UNSEEN")
            if status != "OK":
                return []
            reports = []
            for uid in (data[0] or b"").split():
                status, parts = conn.uid("FETCH", uid, "(BODY.PEEK[])")  # PEEK: stays unread until staged
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None) if status == "OK" else None
                if raw is None:
                    continue
                message = email.message_from_bytes(raw, policy=default_policy)
                sender = str(message.get("From", ""))
                if not allowed(sender, self.senders):
                    continue
                for name, payload in attachments(message):
                    reports.append(Report(uid.decode(), parseaddr(sender)[1], str(message.get("Subject", "")), name,
                                          payload))
            return reports
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def mark_read(self, uids: set[str]) -> None:
        if not uids:
            return
        conn = self._connect(self.host, self.port)
        try:
            conn.login(self.user, self.password)
            conn.select(self.folder)
            for uid in sorted(uids):
                conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
