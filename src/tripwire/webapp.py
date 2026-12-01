"""Owner-only access to the analytics page (analytics/, docs/ANALYTICS.md).

Two ways in, both checked by the page server on every API request:

- Telegram Mini App: the page opens inside Telegram from a `web_app` button; Telegram signs the launch data
  (`initData`) with a key derived from the bot token, so the server checks the signature and that the user is
  the owner (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app).
- A personal link for an ordinary browser: `v1.<issued>.<expires>.<signature>` in the URL fragment (never sent
  to the server in the request line, so it stays out of proxy logs). The signature is an HMAC with a key derived
  from the bot token; `/analytics revoke` invalidates every link issued before that moment.

No secret is stored for this: rotating the bot token revokes everything.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

LINK_DAYS = 30
INIT_DATA_MAX_AGE = 24 * 3600
REVOKED_KEY = "analytics:revoked_before"  # kv key in the bot database (unix seconds)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _link_key(bot_token: str) -> bytes:
    return hmac.new(b"tripwire-analytics-link", bot_token.encode(), hashlib.sha256).digest()


def _link_signature(bot_token: str, owner_id: int, issued: int, expires: int) -> str:
    message = f"v1:{owner_id}:{issued}:{expires}".encode()
    return _b64(hmac.new(_link_key(bot_token), message, hashlib.sha256).digest())


def sign_link(bot_token: str, owner_id: int, *, now: float | None = None, days: int = LINK_DAYS) -> str:
    issued = int(now if now is not None else time.time())
    expires = issued + days * 86400
    return f"v1.{issued}.{expires}.{_link_signature(bot_token, owner_id, issued, expires)}"


def verify_link(token: str, bot_token: str, owner_id: int, *, now: float | None = None,
                revoked_before: int = 0) -> bool:
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "v1" or not bot_token or not owner_id:
        return False
    try:
        issued, expires = int(parts[1]), int(parts[2])
    except ValueError:
        return False
    now = now if now is not None else time.time()
    if expires < now or issued < revoked_before or issued > now + 300:
        return False
    return hmac.compare_digest(parts[3], _link_signature(bot_token, owner_id, issued, expires))


def verify_init_data(init_data: str, bot_token: str, owner_id: int, *, now: float | None = None,
                     max_age: int = INIT_DATA_MAX_AGE) -> bool:
    """Telegram Mini App launch data: valid signature, fresh, and the user is the owner."""
    if not init_data or not bot_token or not owner_id:
        return False
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return False
    received = fields.pop("hash", "")
    if not received:
        return False
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()

    def matches(data: dict[str, str]) -> bool:
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, received)

    # Newer clients add a "signature" field (for third-party Ed25519 checks); the HMAC covers it in current
    # clients, but accept the variant without it as well. Both need the bot token, so neither is weaker.
    if not (matches(fields) or ("signature" in fields and matches({k: v for k, v in fields.items()
                                                                   if k != "signature"}))):
        return False
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", "{}"))
    except (ValueError, json.JSONDecodeError):
        return False
    now = now if now is not None else time.time()
    if auth_date <= 0 or now - auth_date > max_age:
        return False
    return int(user.get("id", 0)) == int(owner_id)


def page_url(base: str, *, asset: str | None = None, at: int | None = None, token: str | None = None) -> str:
    """The page address: optional asset and moment to open at; the browser token goes into the fragment."""
    parts = urlsplit(base if base.endswith("/") else base + "/")
    query = {k: v for k, v in (("asset", asset), ("at", str(at) if at else None)) if v}
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), f"k={token}" if token else ""))
