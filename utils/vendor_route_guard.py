"""Watches, and can close, cafe routes that answer without a sign-in.

Self-contained and copied into hfg-booking and hfg-onboard. By default nothing is
refused: a request without a valid token for the cafe in its path is logged as
``open_route`` (at most once per route every 15 minutes). When those lines have
stopped, set VENDOR_ROUTES_ENFORCED=true and such requests are answered with 401.
hfg-dashboard has the same switch as RBAC_ENFORCEMENT.

A rule marked ALWAYS is refused without that sign-in whatever the switch says. It is
for customer and account data that no screen reads without a login.
"""
import os
import re
import threading
import time

import jwt
from flask import current_app, jsonify, request

LOG_EVERY_SECONDS = 900
ALWAYS = True
_logged: dict = {}
_lock = threading.Lock()


def _enforced() -> bool:
    return (os.getenv("VENDOR_ROUTES_ENFORCED") or "").strip().lower() in ("true", "1", "yes", "on")


def token_vendor_id():
    """The cafe the request's owner or staff token belongs to, or None."""
    header = request.headers.get("Authorization") or ""
    secret = current_app.config.get("JWT_SECRET_KEY") or os.getenv("JWT_SECRET_KEY")
    if not header.startswith("Bearer ") or not secret:
        return None
    try:
        claims = jwt.decode(header[7:], secret, algorithms=["HS256"], options={"verify_sub": False, "require": ["exp"]})
    except jwt.InvalidTokenError:
        return None
    subject = claims.get("sub")
    if isinstance(subject, dict) and subject.get("type") == "vendor":
        value = subject.get("id")
    elif claims.get("scope") == "vendor_access":
        value = claims.get("vendor_id")
    else:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _log_once(rule: str) -> None:
    now = time.monotonic()
    with _lock:
        if now - _logged.get(rule, -LOG_EVERY_SECONDS) < LOG_EVERY_SECONDS:
            return
        _logged[rule] = now
    current_app.logger.warning("open_route %s origin=%s client=%s", rule,
                               request.headers.get("Origin"), request.headers.get("X-Client-Source"))


def install_vendor_route_guard(app, rules, allow=None) -> None:
    """``rules``: (methods, path pattern with a ``vendor`` group[, ALWAYS]). ``allow()`` may accept other callers."""
    compiled = [(frozenset(methods), re.compile(pattern), ALWAYS in always) for methods, pattern, *always in rules]

    @app.before_request
    def _guard_vendor_routes():
        for methods, pattern, always in compiled:
            match = pattern.match(request.path) if request.method in methods else None
            if not match:
                continue
            if token_vendor_id() == int(match["vendor"]) or (allow is not None and allow()):
                return None
            _log_once(f"{request.method} {request.url_rule.rule if request.url_rule else pattern.pattern}")
            if always or _enforced():
                return jsonify(success=False, error="Please sign in again.", message="Please sign in again."), 401
            return None
        return None
