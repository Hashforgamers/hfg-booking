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

import hashlib
import hmac
import os
import re
import threading
import time
from typing import Iterable, Optional

import jwt
from flask import has_request_context, jsonify, request

DEMO_MESSAGE = "Demo mode: changes are not saved"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEMO_SCOPE = "demo_read"
DEFAULT_DEMO_ORIGINS = "https://demo.hashforgamers.com"
CAFE_CLIENT_SOURCES = frozenset({"dashboard", "kiosk"})

_VENDOR_PATH_RE = re.compile(r"/(?:vendors?|cafes?|cafe)/(\d+)(?=/|$)")
# POST endpoints that only compute or read (slot grids, price quotes). The demo
# dashboard may call them; hash-dashboard lib/demo keeps the same list.
READ_ONLY_POST_RE = re.compile(
    r"(?:/getSlotsBatch/vendor/\d+|/flex-booking/quote|/bookings/pricing-preview|/memberships/quote)$"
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


# ---- client IP behind the dashboard's same-origin API proxy -----------------

def client_ip() -> str:
    """The caller's IP. Behind the dashboard proxy (hash-dashboard middleware.ts),
    X-Hash-Client-IP carries it; trust that only with the shared DEMO_PROXY_SECRET."""
    secret = os.getenv("DEMO_PROXY_SECRET") or ""
    sent = request.headers.get("X-Hash-Proxy-Secret") or ""
    forwarded = (request.headers.get("X-Hash-Client-IP") or "").strip()
    if secret and forwarded and hmac.compare_digest(sent.encode(), secret.encode()):
        return forwarded[:64]
    return (request.remote_addr or "unknown").strip()


# ---- request rate limits for demo traffic -----------------------------------

_rl_memory: dict = {}
_rl_lock = threading.Lock()
_rl_redis = None
_rl_redis_ready = False


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name) or default))
    except ValueError:
        return default


def _rate_redis():
    global _rl_redis, _rl_redis_ready
    if not _rl_redis_ready:
        _rl_redis_ready = True
        url = os.getenv("REDIS_URL")
        if url:
            try:
                import redis  # optional dependency
                _rl_redis = redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
            except Exception:
                _rl_redis = None
    return _rl_redis


def _hit(key: str, window: int) -> int:
    client = _rate_redis()
    if client is not None:
        try:
            pipe = client.pipeline()
            pipe.incr(key)
            pipe.expire(key, window + 5)
            return int(pipe.execute()[0])
        except Exception:
            pass
    bucket = key.rsplit(":", 1)[-1]
    with _rl_lock:
        if len(_rl_memory) > 5000:
            for stale in [k for k in _rl_memory if not k.endswith(":" + bucket)]:
                _rl_memory.pop(stale, None)
        _rl_memory[key] = _rl_memory.get(key, 0) + 1
        return _rl_memory[key]


def demo_rate_limit_response(claims: dict):
    """429 when a demo token or a demo client IP has made too many requests in
    the current window (DEMO_RATE_WINDOW_SECONDS, default 300). Else None."""
    window = _int_env("DEMO_RATE_WINDOW_SECONDS", 300)
    now = time.time()
    bucket = int(now // window)
    retry_after = max(1, int((bucket + 1) * window - now))
    token = (request.headers.get("Authorization") or "")[7:]
    token_id = str(claims.get("jti") or hashlib.sha256(token.encode()).hexdigest()[:32])
    checks = (
        ("token", token_id, _int_env("DEMO_RATE_LIMIT_PER_TOKEN", 300)),
        ("ip", client_ip(), _int_env("DEMO_RATE_LIMIT_PER_IP", 600)),
    )
    for kind, ident, limit in checks:
        if _hit(f"demo-rl:{kind}:{ident}:{bucket}", window) > limit:
            response = jsonify({"demo": True, "message": "Too many demo requests. Please wait a moment."})
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            return response
    return None


# ---- private data a demo visitor must never see -----------------------------
# Demo cafes are real rows (Vortex still has the real Instagram connected), so
# demo-token reads of private integrations and owner details are hidden here.

# Reads answered as if the cafe had nothing set up: (path regex, status, body).
DEMO_PRIVATE_READS = (
    (re.compile(r"/bank-details/?$"), 404, {"success": False, "message": "No bank details found"}),
    (re.compile(r"/bank-details/history/?$"), 200, {"success": True, "history": []}),
    (re.compile(r"/documents/\d+/file/?$"), 404, {"success": False, "message": "Document not found"}),
    (re.compile(r"/invoice/?$"), 404, {"success": False, "message": "Invoice not found"}),
    (re.compile(r"/tax-profile/?$"), 200, {"success": True, "taxProfile": None, "tax_profile": None}),
)

# JSON keys whose string values are masked in every demo-token response.
_PRIVATE_KEYS = frozenset({
    "email", "owneremail", "contactemail", "phone", "phonenumber", "mobile", "mobilenumber", "contactphone",
    "contactnumber", "ownerphone", "whatsappnumber", "accountnumber", "fullaccountnumber", "accountno",
    "ifsc", "ifsccode", "upi", "upiid", "fullupiid", "vpa", "pan", "pannumber", "panno", "gst", "gstin",
    "gstnumber", "gstno", "accountholdername", "accountholder", "razorpaycustomerid", "razorpaysubscriptionid",
    "mandateid", "tokenid", "accesstoken", "refreshtoken", "password", "secret",
})
_PRIVATE_SUFFIXES = ("email", "phone", "phonenumber", "mobile", "accountnumber", "upiid")
# Links to uploaded KYC documents are dropped (None), not masked.
_DROPPED_KEYS = frozenset({"documenturl", "fileurl", "signedurl", "documentfileurl"})
MASK = "••••••"


def demo_hides_private() -> bool:
    """True while serving a demo-token request: private integrations read as empty."""
    return has_request_context() and is_demo_claims(bearer_claims())


def _private_key(key) -> bool:
    norm = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return norm in _PRIVATE_KEYS or norm.endswith(_PRIVATE_SUFFIXES)


def _mask_item(key, value):
    norm = re.sub(r"[^a-z0-9]", "", str(key).lower())
    if norm in _DROPPED_KEYS and isinstance(value, str):
        return None
    if _private_key(key) and isinstance(value, str) and value:
        return MASK
    return mask_private(value)


def mask_private(value):
    if isinstance(value, dict):
        return {k: _mask_item(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_private(v) for v in value]
    return value


def demo_private_read_response():
    if request.method not in ("GET", "HEAD"):
        return None
    for pattern, status, body in DEMO_PRIVATE_READS:
        if pattern.search(request.path or ""):
            response = jsonify(dict(body, demo=True))
            response.status_code = status
            response.headers["Cache-Control"] = "no-store"
            return response
    return None


def mask_demo_response(response):
    """after_request: mask owner contact, bank, tax and token fields for demo tokens."""
    try:
        if response.direct_passthrough or not response.is_json or not is_demo_claims(bearer_claims()):
            return response
        data = response.get_json(silent=True)
        if data is None:
            return response
        masked = mask_private(data)
        if masked != data:
            import json as _json
            response.set_data(_json.dumps(masked))
    except Exception:
        pass
    return response


def check_demo_request(allow_write_paths: Iterable[str] = ()):
    """Return a 403/429 response for a request the demo token may not make, else None."""
    claims = bearer_claims()
    path = request.path or ""
    if is_demo_claims(claims):
        limited = demo_rate_limit_response(claims)
        if limited is not None:
            return limited
        origin = (request.headers.get("Origin") or "").rstrip("/")
        if origin and origin not in demo_allowed_origins():
            return demo_block_response("Demo sessions are only accepted from the demo dashboard.")
        targets = request_vendor_ids()
        if targets and not targets <= demo_vendor_ids():
            return demo_block_response("Demo sessions can only open the demo cafes.")
        private = demo_private_read_response()
        if private is not None:
            return private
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
    app.after_request(mask_demo_response)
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
