from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from collections import defaultdict

SESSION_COOKIE = "openpaper_session"
SESSION_TTL_SECONDS = 14 * 24 * 60 * 60
_FAILURE_WINDOW_SECONDS = 10 * 60
_FAILURE_LIMIT = 8
_failures: dict[str, list[float]] = defaultdict(list)


def auth_settings(
    user: str | None = None,
    password: str | None = None,
    secret: str | None = None,
) -> tuple[str, str, str, bool]:
    resolved_user = user if user is not None else os.environ.get(
        "OPENPAPER_AUTH_USER",
        "openpaper",
    )
    resolved_password = password if password is not None else os.environ.get(
        "OPENPAPER_AUTH_PASSWORD",
        "",
    )
    resolved_secret = secret if secret is not None else os.environ.get(
        "OPENPAPER_AUTH_SECRET",
        "",
    )
    if not resolved_secret:
        resolved_secret = hashlib.sha256(
            b"openpaper-session|" + resolved_password.encode()
        ).hexdigest()
    return resolved_user, resolved_password, resolved_secret, bool(resolved_password)


def values_match(left: str, right: str) -> bool:
    return hmac.compare_digest(
        hashlib.sha256(left.encode()).digest(),
        hashlib.sha256(right.encode()).digest(),
    )


def issue_session(username: str, secret: str, now: float | None = None) -> str:
    issued_at = time.time() if now is None else now
    payload = json.dumps(
        {"u": username, "exp": int(issued_at) + SESSION_TTL_SECONDS},
        separators=(",", ":"),
    ).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def read_session(token: str, secret: str, now: float | None = None) -> str | None:
    body, separator, signature = token.partition(".")
    if not body or not separator or not signature:
        return None
    expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        expires_at = int(payload["exp"])
        username = str(payload["u"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    current = time.time() if now is None else now
    if expires_at < current or not username:
        return None
    return username


def client_address(forwarded_for: str | None, fallback: str) -> str:
    if forwarded_for:
        return forwarded_for.split(",")[-1].strip() or fallback
    return fallback


def is_limited(address: str, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    recent = [
        stamp
        for stamp in _failures[address]
        if current - stamp < _FAILURE_WINDOW_SECONDS
    ]
    _failures[address] = recent
    return len(recent) >= _FAILURE_LIMIT


def register_failure(address: str, now: float | None = None) -> None:
    current = time.time() if now is None else now
    _failures[address].append(current)


def clear_failures(address: str | None = None) -> None:
    if address is None:
        _failures.clear()
        return
    _failures.pop(address, None)
