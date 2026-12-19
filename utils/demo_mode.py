"""Public demo mode guard (demo.hashforgamers.com).

The demo cafes (DEMO_VENDOR_IDS, default "41,98", owned by vendor account
DEMO_ACCOUNT_ID, default 17) are open to the public through a read-only demo
token: a JWT with the claim ``demo: true`` and scope ``demo_read`` issued by
hfg-login-service (POST /api/auth/demo-login, then /api/validatePin with the
demo owner PIN).

This module is self-contained and copied into each Flask backend:

* ``install_demo_guard(app)`` rejects every write (anything but GET, HEAD and
  OPTIONS) made with a demo token, and any request made with a demo token that
  targets a cafe outside the demo set. The answer is
  403 {"demo": true, "message": "Demo mode: changes are not saved"}.
* ``is_demo_vendor`` / ``side_effects_blocked`` let senders (WhatsApp, email,
  Instagram, payments, kiosk/PC commands) skip demo cafes.
* ``not_demo_sql`` / ``demo_vendor_ids`` let public and admin listings hide the
  demo cafes.

The demo claim is read without verifying the signature on purpose: a forged
"demo" token can only restrict its own holder. Endpoints keep verifying tokens
as they did before.
"""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

import jwt
from flask import jsonify, request

DEMO_MESSAGE = "Demo mode: changes are not saved"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEMO_SCOPE = "demo_read"
DEFAULT_DEMO_ORIGINS = "https://demo.hashforgamers.com"
CAFE_CLIENT_SOURCES = frozenset({"dashboard", "kiosk"})

_VENDOR_PATH_RE = re.compile(r"/(?:vendors?|cafes?|cafe)/(\d+)(?=/|$)")
# POST endpoints that only compute or read (slot grids, price quotes). The demo
# dashboard may call them; hash-dashboard lib/demo keeps the same list.
READ_ONLY_POST_RE = re.compile(
    r"(?:/getSlotsBatch/vendor/\d+|/flex-booking/quote|/bookings/pricing-preview)$"
)
_VENDOR_KEYS = ("vendor_id", "vendorId", "cafe_id", "cafeId")


def _truthy(value: Optional[str], default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_ids(raw: str) -> frozenset:
    ids = set()
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return frozenset(ids)


def demo_vendor_ids() -> frozenset:
    """Demo cafe ids from DEMO_VENDOR_IDS (default "41,98"). Empty string disables."""
    return _parse_ids(os.getenv("DEMO_VENDOR_IDS", "41,98"))


def demo_account_id() -> Optional[int]:
    raw = str(os.getenv("DEMO_ACCOUNT_ID", "17") or "").strip()
    return int(raw) if raw.isdigit() else None


def demo_allowed_origins() -> frozenset:
    raw = os.getenv("DEMO_ALLOWED_ORIGINS", DEFAULT_DEMO_ORIGINS)
    return frozenset(o.strip().rstrip("/") for o in str(raw).split(",") if o.strip())


def is_demo_vendor(vendor_id) -> bool:
    try:
        return int(vendor_id) in demo_vendor_ids()
    except (TypeError, ValueError):
        return False


def side_effects_blocked(vendor_id) -> bool:
    """True when WhatsApp, email, Instagram, payment or kiosk side effects must be skipped."""
    return is_demo_vendor(vendor_id)


def not_demo_sql(column: str) -> str:
    """SQL condition that drops demo cafes. Ids are parsed integers, never user input."""
    ids = sorted(demo_vendor_ids())
    if not ids:
        return "TRUE"
    return f"({column} IS NULL OR {column} NOT IN ({', '.join(str(i) for i in ids)}))"


def filter_out_demo(rows: Iterable, key: str = "vendor_id") -> list:
    """Drop demo cafes from a list of dicts (or objects) keyed by ``key``."""
    ids = demo_vendor_ids()
    kept = []
    for row in rows or []:
        value = row.get(key) if isinstance(row, dict) else getattr(row, key, None)
        try:
            if value is not None and int(value) in ids:
                continue
        except (TypeError, ValueError):
            pass
        kept.append(row)
    return kept


def bearer_claims() -> Optional[dict]:
    header = request.headers.get("Authorization") or ""
    if not header.startswith("Bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    if not token or token.count(".") != 2:
        return None
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
    except Exception:
        return None
    return claims if isinstance(claims, dict) else None


def is_demo_claims(claims: Optional[dict]) -> bool:
    if not isinstance(claims, dict):
        return False
    return claims.get("demo") is True or claims.get("scope") == DEMO_SCOPE


def is_demo_request() -> bool:
    return is_demo_claims(bearer_claims())


def request_vendor_ids() -> set:
    """Cafe ids a request names in its path, query string or JSON body."""
    found = set()
    for match in _VENDOR_PATH_RE.finditer(request.path or ""):
        found.add(int(match.group(1)))
    for key in _VENDOR_KEYS:
        value = request.args.get(key)
        if value is not None and str(value).strip().isdigit():
            found.add(int(str(value).strip()))
    if request.method not in READ_METHODS and request.is_json:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            for key in _VENDOR_KEYS:
                value = body.get(key)
                if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
                    found.add(int(value))
    return found


def demo_block_response(message: str = DEMO_MESSAGE, status: int = 403):
    return jsonify({"demo": True, "message": message}), status


def check_demo_request(allow_write_paths: Iterable[str] = ()):
    """Return a 403 response for a request the demo token may not make, else None."""
    claims = bearer_claims()
    path = request.path or ""
    if is_demo_claims(claims):
        origin = (request.headers.get("Origin") or "").rstrip("/")
        if origin and origin not in demo_allowed_origins():
            return demo_block_response("Demo sessions are only accepted from the demo dashboard.")
        targets = request_vendor_ids()
        if targets and not targets <= demo_vendor_ids():
            return demo_block_response("Demo sessions can only open the demo cafes.")
        if request.method in READ_METHODS:
            return None
        if request.method == "POST" and READ_ONLY_POST_RE.search(path):
            return None
        if any(path == p or path.startswith(p.rstrip("/") + "/") for p in allow_write_paths):
            return None
        return demo_block_response()

    if request.method in READ_METHODS:
        return None
    # Optional: also refuse anonymous writes that name a demo cafe. Off by default
    # because kiosk, TV and service-to-service calls may not send a bearer token.
    if _truthy(os.getenv("DEMO_BLOCK_ANON_WRITES"), False) and not request.headers.get("Authorization"):
        if request_vendor_ids() & demo_vendor_ids():
            return demo_block_response()
    return None


def install_demo_guard(app, allow_write_paths: Iterable[str] = ()):
    """Register the guard to run before every other before_request handler."""
    allowed = tuple(allow_write_paths)

    def _demo_guard():
        return check_demo_request(allowed)

    app.before_request_funcs.setdefault(None, []).insert(0, _demo_guard)
    return _demo_guard


def is_cafe_staff_claims(claims: Optional[dict]) -> bool:
    """A cafe owner, staff or demo session (not a gamer)."""
    if not isinstance(claims, dict):
        return False
    if is_demo_claims(claims) or claims.get("scope") == "vendor_access":
        return True
    sub = claims.get("sub")
    return isinstance(sub, dict) and sub.get("type") == "vendor"


def install_public_hide(app, path_patterns: Iterable[str]):
    """Hide demo cafes from gamer-facing endpoints (Hash app, website).

    A request whose path matches one of ``path_patterns`` (regular expressions)
    and names a demo cafe answers 404 unless it comes from a cafe session (owner,
    staff or demo dashboard token, or the X-Client-Source header the dashboard and
    kiosk send), which still needs the data.
    """
    compiled = tuple(re.compile(p) for p in path_patterns)

    def _hide_demo_cafes():
        if request.method == "OPTIONS" or not demo_vendor_ids():
            return None
        path = request.path or ""
        if not any(p.search(path) for p in compiled):
            return None
        if not (request_vendor_ids() & demo_vendor_ids()):
            return None
        if is_cafe_staff_claims(bearer_claims()):
            return None
        # The cafe dashboard and kiosk tag every call (lib/network-runtime.ts);
        # the Hash app does not. Hiding is about listings, not access control.
        if (request.headers.get("X-Client-Source") or "").strip().lower() in CAFE_CLIENT_SOURCES:
            return None
        return jsonify({"message": "Cafe not found"}), 404

    app.before_request_funcs.setdefault(None, []).insert(0, _hide_demo_cafes)
    return _hide_demo_cafes
