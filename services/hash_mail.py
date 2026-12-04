"""Hash For Gamers email engine.

One copy of this file (and hash_mail_templates.py) lives in every backend
that sends email. Keep the copies identical: the super admin console edits
templates stored in Postgres, and every service renders them with this code.

    from services.hash_mail import send_template
    send_template("booking.confirmed", [email], {"gamer_name": "Asha", ...})

How a send works
  1. The template is loaded from ``email_templates`` (published version),
     falling back to the built-in default in hash_mail_templates.py when the
     table or row is missing, so email never stops because of the database.
  2. Blocks are rendered to table-based, inline-styled HTML (works in Gmail,
     Outlook and Apple Mail) plus a plain-text alternative.
  3. From / Reply-To come from ``email_settings`` (super admin > Email >
     Sender), then MAIL_* env vars. Non-transactional mail gets
     List-Unsubscribe + List-Unsubscribe-Post (RFC 8058 one-click) and is
     skipped for addresses in ``email_suppressions``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy as email_policy
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import quote

from flask import current_app, has_app_context

from .hash_mail_templates import DEFAULT_TEMPLATES

ENGINE_VERSION = "2026-12-04"
CACHE_SECONDS = 60
NON_TRANSACTIONAL = {"marketing", "announcement"}

DEFAULT_LOGO = "https://res.cloudinary.com/dxjjigepf/image/upload/v1774472024/hash_for_gamer_logo_d1v4wc.png"

DEFAULT_SETTINGS: dict[str, Any] = {
    "brand_name": "Hash For Gamers",
    "from_name": "Hash For Gamers",
    "from_email": "notifications@hashforgamers.com",
    "marketing_from_email": "updates@hashforgamers.com",
    "reply_to": "support@hashforgamers.com",
    "support_email": "support@hashforgamers.com",
    "website_url": "https://hashforgamers.com",
    "logo_url": DEFAULT_LOGO,
    "accent_color": "#22c55e",
    "button_color": "#2563eb",
    "theme": "dark",
    "postal_address": "",
    "footer_note": "You are receiving this email because you have an account with Hash For Gamers.",
    "unsubscribe_base_url": "",
    "active": False,  # sender block only applies after super admin saves it
}

THEMES = {
    "dark": {
        "page": "#050912", "card": "#0b1220", "border": "#1e2a44", "panel": "#101a2e",
        "text": "#e5e7eb", "muted": "#9fb0c6", "heading": "#ffffff", "footer": "#091122",
        "link": "#60a5fa",
    },
    "light": {
        "page": "#f3f5f9", "card": "#ffffff", "border": "#e2e8f0", "panel": "#f8fafc",
        "text": "#1f2937", "muted": "#64748b", "heading": "#0f172a", "footer": "#f8fafc",
        "link": "#2563eb",
    },
}

TONES = {
    "info": ("#0a1f45", "#1d4ed8", "#bfdbfe", "#eff6ff", "#93c5fd", "#1e3a8a"),
    "success": ("#06231a", "#15803d", "#bbf7d0", "#f0fdf4", "#86efac", "#14532d"),
    "warning": ("#2b170a", "#b45309", "#fde68a", "#fffbeb", "#fcd34d", "#78350f"),
    "danger": ("#2b0b10", "#b91c1c", "#fecaca", "#fef2f2", "#fca5a5", "#7f1d1d"),
}

BLOCK_TYPES = {
    "heading", "text", "button", "code", "details", "table", "list",
    "callout", "image", "divider", "spacer", "html", "columns",
}

_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()
_warned: set[str] = set()


# --------------------------------------------------------------------------- #
# Data access (raw SQL through the app's Flask-SQLAlchemy engine)
# --------------------------------------------------------------------------- #
def _engine():
    if not has_app_context():
        return None
    ext = current_app.extensions.get("sqlalchemy")
    if ext is None:
        return None
    engine = getattr(ext, "engine", None)  # Flask-SQLAlchemy 3.x
    if engine is None and hasattr(ext, "db"):  # 2.x state object
        engine = ext.db.engine
    return engine


def _query(sql: str, params: dict | None = None) -> list[dict]:
    from sqlalchemy import text

    engine = _engine()
    if engine is None:
        return []
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params or {}).mappings().all()
        return [dict(r) for r in rows]


def _execute(sql: str, params: dict | None = None) -> None:
    from sqlalchemy import text

    engine = _engine()
    if engine is None:
        return
    with engine.begin() as conn:
        conn.execute(text(sql), params or {})


def _cached(key: str, loader, ttl: int = CACHE_SECONDS):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    try:
        value = loader()
    except Exception as exc:  # table missing, DB down: fall back to defaults
        if key not in _warned:
            _warned.add(key)
            _log("warning", "hash_mail: %s lookup failed, using built-in defaults (%s)", key, str(exc).splitlines()[0][:200])
        value = None
    with _cache_lock:
        _cache[key] = (now + ttl, value)
    return value


def money(value) -> str:
    """Format a rupee amount the same way in every email."""
    try:
        return f"\u20b9{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return str(value or "")


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _as_json(value):
    if isinstance(value, (dict, list)) or value is None:
        return value
    try:
        return json.loads(value)
    except Exception:
        return None


def load_settings() -> dict:
    stored = _cached("settings", lambda: (_query("SELECT settings FROM email_settings WHERE id = 1") or [{}])[0].get("settings"))
    settings = dict(DEFAULT_SETTINGS)
    stored = _as_json(stored) or {}
    settings.update({k: v for k, v in stored.items() if v not in (None, "")})
    settings["active"] = bool(stored.get("active"))
    if not settings["active"]:
        # Until super admin switches the sender on, keep pointing people at the
        # inbox the deployment already uses, so replies never bounce.
        cfg = current_app.config if has_app_context() else {}
        env_sender = cfg.get("MAIL_DEFAULT_SENDER") or os.getenv("MAIL_DEFAULT_SENDER") or ""
        if isinstance(env_sender, (tuple, list)):
            env_sender = env_sender[1]
        env_addr = os.getenv("MAIL_REPLY_TO") or parseaddr(str(env_sender))[1]
        if re.match(r"^no-?reply@", env_addr or "", re.I):
            env_addr = "support@" + env_addr.split("@", 1)[1]
        if env_addr and not stored.get("support_email"):
            settings["support_email"] = env_addr
    return settings


def load_template(key: str) -> dict | None:
    """Published template: DB row if present, else the built-in default."""
    def loader():
        rows = _query(
            "SELECT key, name, category, subject, preheader, blocks, version "
            "FROM email_templates WHERE key = :key",
            {"key": key},
        )
        return rows[0] if rows else None

    row = _cached("tpl:" + key, loader)
    default = DEFAULT_TEMPLATES.get(key)
    if row:
        blocks = _as_json(row.get("blocks"))
        if isinstance(blocks, list) and blocks:
            merged = dict(default or {})
            merged.update({
                "key": key,
                "name": row.get("name") or merged.get("name") or key,
                "category": row.get("category") or merged.get("category") or "transactional",
                "subject": row.get("subject") or merged.get("subject") or "",
                "preheader": row.get("preheader") or "",
                "blocks": blocks,
                "version": row.get("version") or 1,
                "source": "custom",
            })
            return merged
    if default:
        return {**default, "key": key, "version": 0, "source": "default"}
    return None


def is_suppressed(email: str, category: str) -> bool:
    if category not in NON_TRANSACTIONAL:
        return False
    try:
        rows = _query(
            "SELECT 1 FROM email_suppressions WHERE email = :email AND (category = 'all' OR category = :cat) LIMIT 1",
            {"email": email.strip().lower(), "cat": category},
        )
        return bool(rows)
    except Exception:
        return False


def _log_send(key: str, recipient: str, status: str, message_id: str = "", error: str = "") -> None:
    try:
        _execute(
            "INSERT INTO email_send_log (template_key, recipient, status, message_id, error, service) "
            "VALUES (:k, :r, :s, :m, :e, :svc)",
            {"k": key, "r": recipient[:320], "s": status, "m": message_id[:255], "e": error[:500],
             "svc": (os.getenv("SERVICE_NAME") or os.getenv("RENDER_SERVICE_NAME") or "")[:80]},
        )
    except Exception:
        pass  # logging must never block delivery


def _log(level: str, msg: str, *args) -> None:
    if has_app_context():
        getattr(current_app.logger, level)(msg, *args)


# --------------------------------------------------------------------------- #
# Variable substitution
# --------------------------------------------------------------------------- #
_VAR = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*(?:\|\s*([^}]*?))?\s*\}\}")


def _lookup(ctx: dict, path: str):
    cur: Any = ctx
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _fmt(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y, %I:%M %p")
    return str(value)


def fill(text: str, ctx: dict) -> str:
    """Plain substitution (no escaping): used for subjects and text output."""
    def repl(m):
        val = _lookup(ctx, m.group(1))
        out = _fmt(val)
        return out if out != "" else (m.group(2) or "")
    return _VAR.sub(repl, str(text or ""))


def _inline(text: str, ctx: dict, theme: dict) -> str:
    """Escape, substitute variables, then apply a tiny safe markdown subset:
    **bold**, *italic*, [label](https://url) and line breaks."""
    filled = fill(text, ctx)
    out = html.escape(filled)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"<em>\1</em>", out)

    def link(m):
        label, url = m.group(1), html.unescape(m.group(2))
        if not _safe_url(url):
            return label
        return f'<a href="{html.escape(url, quote=True)}" style="color:{theme["link"]};text-decoration:underline;">{label}</a>'

    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, out)
    return out.replace("\n", "<br />")


def _safe_url(url: str) -> bool:
    return bool(re.match(r"^(https?://|mailto:|tel:)", str(url or "").strip(), re.I))


def _truthy(ctx: dict, cond: str) -> bool:
    cond = (cond or "").strip()
    if not cond:
        return True
    negate = cond.startswith("!")
    name = cond[1:].strip() if negate else cond
    if "==" in name:
        left, right = [p.strip() for p in name.split("==", 1)]
        result = _fmt(_lookup(ctx, left)).lower() == right.strip("'\"").lower()
    else:
        val = _lookup(ctx, name)
        result = bool(val) and val not in ("0", "false", "False", 0)
    return not result if negate else result


# --------------------------------------------------------------------------- #
# Block rendering
# --------------------------------------------------------------------------- #
def _p(theme, style=""):
    return f'margin:0 0 16px;font-size:15px;line-height:1.65;color:{theme["text"]};{style}'


def _render_block(block: dict, ctx: dict, s: dict, theme: dict) -> tuple[str, str]:
    """Returns (html, text) for one block."""
    t = block.get("type")
    align = block.get("align") or "left"
    if t == "heading":
        size = {1: 24, 2: 19, 3: 16}.get(int(block.get("level") or 2), 19)
        txt = fill(block.get("text"), ctx)
        return (
            f'<h{int(block.get("level") or 2)} style="margin:8px 0 12px;font-size:{size}px;line-height:1.35;'
            f'font-weight:700;color:{theme["heading"]};text-align:{align};">{_inline(block.get("text"), ctx, theme)}</h{int(block.get("level") or 2)}>',
            txt.upper() if int(block.get("level") or 2) == 1 else txt,
        )
    if t == "text":
        tone = theme["muted"] if block.get("muted") else theme["text"]
        size = "13px" if block.get("small") else "15px"
        paras = [x for x in str(block.get("text") or "").split("\n\n")]
        h = "".join(
            f'<p style="margin:0 0 16px;font-size:{size};line-height:1.65;color:{tone};text-align:{align};">{_inline(p, ctx, theme)}</p>'
            for p in paras if fill(p, ctx).strip()
        )
        return h, "\n\n".join(_md_text(fill(p, ctx)) for p in paras if fill(p, ctx).strip())
    if t == "button":
        url = fill(block.get("url"), ctx).strip()
        label = fill(block.get("label"), ctx).strip() or "Open"
        if not _safe_url(url):
            return "", ""
        color = block.get("color") or s.get("button_color") or "#2563eb"
        if block.get("style") == "danger":
            color = "#dc2626"
        elif block.get("style") == "success":
            color = "#16a34a"
        width = "100%" if block.get("full_width", True) else "auto"
        return (
            f'<table role="presentation" cellpadding="0" cellspacing="0" width="{width}" style="margin:8px 0 20px;">'
            f'<tr><td align="center" bgcolor="{color}" style="background-color:{color};border-radius:8px;">'
            f'<a href="{html.escape(url, quote=True)}" target="_blank" style="display:block;padding:14px 22px;font-size:16px;'
            f'line-height:1.4;font-weight:700;color:#ffffff;text-decoration:none;">{html.escape(label)}</a>'
            f'</td></tr></table>',
            f"{label}: {url}",
        )
    if t == "code":
        value = fill(block.get("value"), ctx).strip()
        label = fill(block.get("label"), ctx).strip()
        if not value:
            return "", ""
        return (
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:8px 0 20px;">'
            f'<tr><td align="center" bgcolor="{theme["panel"]}" style="background:{theme["panel"]};border:1px solid {theme["border"]};'
            f'border-radius:10px;padding:18px;">'
            + (f'<div style="font-size:13px;color:{theme["muted"]};margin-bottom:6px;">{html.escape(label)}</div>' if label else "")
            + f'<div style="font-family:\'Courier New\',monospace;font-size:32px;letter-spacing:6px;font-weight:700;color:{theme["heading"]};">'
              f'{html.escape(value)}</div></td></tr></table>',
            f"{label + ': ' if label else ''}{value}",
        )
    if t == "details":
        rows_html, rows_txt = [], []
        for row in block.get("rows") or []:
            if row.get("show_if") and not _truthy(ctx, row["show_if"]):
                continue
            label = fill(row.get("label"), ctx).strip()
            value = fill(row.get("value"), ctx).strip()
            if not value:
                continue
            strong = "font-weight:700;color:" + (s.get("accent_color") if row.get("highlight") else theme["heading"]) + ";"
            rows_html.append(
                f'<tr><td style="padding:10px 14px;border-bottom:1px solid {theme["border"]};color:{theme["muted"]};font-size:13px;width:42%;vertical-align:top;">{html.escape(label)}</td>'
                f'<td style="padding:10px 14px;border-bottom:1px solid {theme["border"]};font-size:14px;{strong}overflow-wrap:anywhere;word-break:break-word;">{html.escape(value)}</td></tr>'
            )
            rows_txt.append(f"{label}: {value}")
        if not rows_html:
            return "", ""
        title = fill(block.get("title"), ctx).strip()
        head = f'<div style="font-size:13px;font-weight:700;color:{s.get("accent_color")};margin:4px 0 8px;">{html.escape(title)}</div>' if title else ""
        return (
            head + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{theme["panel"]}" '
            f'style="background:{theme["panel"]};border:1px solid {theme["border"]};border-radius:10px;border-collapse:separate;margin:0 0 20px;table-layout:fixed;">'
            + "".join(rows_html) + "</table>",
            (title + "\n" if title else "") + "\n".join(rows_txt),
        )
    if t == "table":
        items = _lookup(ctx, block.get("source") or "") or []
        cols = block.get("columns") or []
        if not isinstance(items, list) or not items or not cols:
            return "", ""
        title = fill(block.get("title"), ctx).strip()
        th = "".join(
            f'<th style="padding:9px 10px;text-align:{c.get("align") or "left"};font-size:12px;color:{theme["muted"]};border-bottom:1px solid {theme["border"]};">{html.escape(c.get("label") or "")}</th>'
            for c in cols
        )
        trs, txt_rows = [], []
        for item in items:
            item_ctx = {**ctx, **(item if isinstance(item, dict) else {})}
            cells = [fill(c.get("value") or "{{" + (c.get("key") or "") + "}}", item_ctx) for c in cols]
            trs.append("<tr>" + "".join(
                f'<td style="padding:9px 10px;text-align:{c.get("align") or "left"};font-size:13px;color:{theme["text"]};border-bottom:1px solid {theme["border"]};overflow-wrap:anywhere;">{html.escape(v)}</td>'
                for c, v in zip(cols, cells)
            ) + "</tr>")
            txt_rows.append(" | ".join(v for v in cells if v))
        footer = ""
        fl, fv = fill(block.get("footer_label"), ctx).strip(), fill(block.get("footer_value"), ctx).strip()
        if fl and fv:
            footer = (f'<tr><td colspan="{len(cols) - 1}" style="padding:10px;text-align:right;font-weight:700;color:{s.get("accent_color")};">{html.escape(fl)}</td>'
                      f'<td style="padding:10px;text-align:right;font-weight:700;color:{s.get("accent_color")};">{html.escape(fv)}</td></tr>')
            txt_rows.append(f"{fl}: {fv}")
        head = f'<div style="font-size:13px;font-weight:700;color:{s.get("accent_color")};margin:4px 0 8px;">{html.escape(title)}</div>' if title else ""
        return (
            head + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{theme["panel"]}" '
            f'style="background:{theme["panel"]};border:1px solid {theme["border"]};border-radius:10px;border-collapse:separate;margin:0 0 20px;">'
            f"<tr>{th}</tr>{''.join(trs)}{footer}</table>",
            (title + "\n" if title else "") + "\n".join(txt_rows),
        )
    if t == "list":
        source = block.get("source")
        items = _lookup(ctx, source) if source else block.get("items")
        if not isinstance(items, list):
            items = []
        items = [fill(i if isinstance(i, str) else (i.get("text") if isinstance(i, dict) else str(i)), ctx).strip() for i in items]
        items = [i for i in items if i]
        if not items:
            return "", ""
        marker = {"check": "&#10003;", "cross": "&#10005;", "number": None}.get(block.get("style") or "bullet", "&#8226;")
        color = {"check": s.get("accent_color"), "cross": "#ef4444"}.get(block.get("style") or "", theme["muted"])
        lis = "".join(
            f'<tr><td width="22" style="vertical-align:top;padding:3px 0;color:{color};font-size:14px;">{marker or str(n) + "."}</td>'
            f'<td style="padding:3px 0;font-size:14px;line-height:1.6;color:{theme["text"]};">{_inline(i, {}, theme)}</td></tr>'
            for n, i in enumerate(items, 1)
        )
        return (f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin:0 0 18px;">{lis}</table>',
                "\n".join(f"- {_md_text(i)}" for i in items))
    if t == "callout":
        tone = TONES.get(block.get("tone") or "info", TONES["info"])
        dark = s.get("theme", "dark") != "light"
        bg, border, fg = (tone[0], tone[1], tone[2]) if dark else (tone[3], tone[4], tone[5])
        title = fill(block.get("title"), ctx).strip()
        body = _inline(block.get("text"), ctx, theme)
        return (
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 20px;">'
            f'<tr><td bgcolor="{bg}" style="background:{bg};border:1px solid {border};border-radius:10px;padding:14px 16px;color:{fg};font-size:14px;line-height:1.6;">'
            + (f'<div style="font-size:12px;letter-spacing:.06em;text-transform:uppercase;font-weight:700;margin-bottom:4px;">{html.escape(title)}</div>' if title else "")
            + f"{body}</td></tr></table>",
            (f"{title.upper()}: " if title else "") + _md_text(fill(block.get("text"), ctx)),
        )
    if t == "image":
        src = fill(block.get("src"), ctx).strip()
        if not src.startswith("https://"):
            return "", ""
        alt = fill(block.get("alt"), ctx).strip() or s.get("brand_name", "")
        width = int(block.get("width") or 512)
        img = (f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt)}" width="{width}" '
               f'style="display:block;max-width:100%;height:auto;border:0;border-radius:10px;margin:0 auto;" />')
        href = fill(block.get("href"), ctx).strip()
        if _safe_url(href):
            img = f'<a href="{html.escape(href, quote=True)}" target="_blank">{img}</a>'
        return f'<div style="margin:0 0 20px;text-align:{align};">{img}</div>', (f"[{alt}]" if alt else "")
    if t == "divider":
        return f'<div style="height:1px;line-height:1px;background:{theme["border"]};margin:8px 0 20px;">&nbsp;</div>', "----"
    if t == "spacer":
        hgt = max(4, min(int(block.get("height") or 16), 80))
        return f'<div style="height:{hgt}px;line-height:{hgt}px;">&nbsp;</div>', ""
    if t == "html":
        # Raw HTML for advanced layouts. Variables are HTML-escaped; values
        # marked {{{name}}} are inserted as already-rendered HTML (server-built only).
        raw = str(block.get("html") or "")
        raw = re.sub(r"\{\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}\}", lambda m: str(_lookup(ctx, m.group(1)) or ""), raw)
        raw = _VAR.sub(lambda m: html.escape(_fmt(_lookup(ctx, m.group(1))) or (m.group(2) or "")), raw)
        raw = re.sub(r"<\s*(script|iframe|object|embed|form)[^>]*>.*?<\s*/\s*\1\s*>", "", raw, flags=re.I | re.S)
        raw = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*')", "", raw, flags=re.I)
        return raw, email_text(raw)
    if t == "columns":
        cols = block.get("columns") or []
        cells, texts = [], []
        for col in cols[:3]:
            inner_h, inner_t = _render_blocks(col.get("blocks") or [], ctx, s, theme)
            cells.append(f'<td class="hfg-col" valign="top" style="padding:0 4px;width:{int(100 / max(len(cols[:3]), 1))}%;">{inner_h}</td>')
            texts.append(inner_t)
        return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0;"><tr>{"".join(cells)}</tr></table>',
                "\n\n".join(texts))
    return "", ""


def _md_text(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", str(text or ""))
    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r"\1 (\2)", text)


def _render_blocks(blocks: list, ctx: dict, s: dict, theme: dict) -> tuple[str, str]:
    parts_h, parts_t = [], []
    for block in blocks or []:
        if not isinstance(block, dict) or block.get("type") not in BLOCK_TYPES:
            continue
        if block.get("hidden"):
            continue
        if block.get("show_if") and not _truthy(ctx, block["show_if"]):
            continue
        h, t = _render_block(block, ctx, s, theme)
        if h:
            parts_h.append(h)
        if t:
            parts_t.append(t)
    return "".join(parts_h), "\n\n".join(parts_t)


# --------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------- #
def layout(subject: str, preheader: str, content_html: str, s: dict, *, unsubscribe_url: str = "") -> str:
    theme = THEMES.get(s.get("theme") or "dark", THEMES["dark"])
    brand = html.escape(s.get("brand_name") or "Hash For Gamers")
    logo = s.get("logo_url") or DEFAULT_LOGO
    support = s.get("support_email") or DEFAULT_SETTINGS["support_email"]
    site = s.get("website_url") or DEFAULT_SETTINGS["website_url"]
    pre = html.escape(" ".join(str(preheader or "").split())[:180])
    # Padding after the preheader stops Gmail pulling body text into the preview.
    pre_pad = "&#847;&zwnj;&nbsp;" * 40
    footer_bits = [
        f'Need help? Write to <a href="mailto:{html.escape(support)}" style="color:{theme["link"]};text-decoration:none;">{html.escape(support)}</a>',
    ]
    if s.get("footer_note"):
        footer_bits.append(html.escape(s["footer_note"]))
    if s.get("postal_address"):
        footer_bits.append(html.escape(s["postal_address"]))
    if unsubscribe_url:
        footer_bits.append(f'<a href="{html.escape(unsubscribe_url, quote=True)}" style="color:{theme["muted"]};text-decoration:underline;">Unsubscribe</a> from these emails')
    footer_bits.append(f'&copy; {datetime.now().year} {brand} &middot; <a href="{html.escape(site, quote=True)}" style="color:{theme["muted"]};text-decoration:none;">{html.escape(re.sub(r"^https?://", "", site).rstrip("/"))}</a>')
    footer = "<br />".join(footer_bits)
    color_scheme = "light dark" if s.get("theme") != "light" else "light"
    return f"""<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<meta http-equiv="X-UA-Compatible" content="IE=edge" />
<meta name="color-scheme" content="{color_scheme}" />
<meta name="supported-color-schemes" content="{color_scheme}" />
<meta name="format-detection" content="telephone=no,date=no,address=no,email=no" />
<title>{html.escape(subject or brand)}</title>
<style>
  body {{ margin:0; padding:0; -webkit-text-size-adjust:100%; }}
  table {{ border-collapse:collapse; }}
  img {{ border:0; outline:none; text-decoration:none; }}
  @media screen and (max-width:600px) {{
    .hfg-pad {{ padding-left:20px !important; padding-right:20px !important; }}
    .hfg-col {{ display:block !important; width:100% !important; padding:0 !important; }}
  }}
</style>
</head>
<body style="margin:0;padding:0;background-color:{theme['page']};font-family:Arial,Helvetica,sans-serif;color:{theme['text']};">
<div style="display:none;font-size:1px;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all;">{pre}{pre_pad}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{theme['page']}" style="background-color:{theme['page']};">
<tr><td align="center" style="padding:24px 12px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;">
    <tr><td class="hfg-pad" style="padding:0 4px 14px;">
      <table role="presentation" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align:middle;padding-right:10px;"><img src="{html.escape(logo, quote=True)}" alt="{brand}" width="40" height="40" style="display:block;width:40px;height:40px;border-radius:10px;" /></td>
        <td style="vertical-align:middle;font-size:13px;letter-spacing:.08em;text-transform:uppercase;font-weight:700;color:{s.get('accent_color') or '#22c55e'};">{brand}</td>
      </tr></table>
    </td></tr>
    <tr><td class="hfg-pad" bgcolor="{theme['card']}" style="background-color:{theme['card']};border:1px solid {theme['border']};border-radius:14px;padding:28px 28px 12px;">
      {content_html}
    </td></tr>
    <tr><td class="hfg-pad" style="padding:18px 8px 8px;color:{theme['muted']};font-size:12px;line-height:1.7;text-align:center;">
      {footer}
    </td></tr>
  </table>
</td></tr>
</table>
</body>
</html>"""


# --------------------------------------------------------------------------- #
# Rendering API
# --------------------------------------------------------------------------- #
@dataclass
class RenderedEmail:
    key: str
    subject: str
    html: str
    text: str
    preheader: str
    category: str
    version: int = 0
    source: str = "default"
    unsubscribe_url: str = ""
    warnings: list = field(default_factory=list)


def _sample_context(tpl: dict) -> dict:
    ctx = {}
    for var in tpl.get("variables") or []:
        ctx[var["name"]] = var.get("sample", "")
    ctx.update(tpl.get("sample_lists") or {})
    return ctx


def render(key: str, context: dict | None = None, *, override: dict | None = None,
           settings: dict | None = None, recipient: str = "", sample: bool = False) -> RenderedEmail:
    tpl = load_template(key) if key else None
    if override:
        tpl = {**(tpl or DEFAULT_TEMPLATES.get(key) or {"key": key, "category": "transactional"}), **override}
    if not tpl:
        raise KeyError(f"Unknown email template '{key}'")
    s = settings or load_settings()
    theme = THEMES.get(s.get("theme") or "dark", THEMES["dark"])
    ctx = {**(_sample_context(DEFAULT_TEMPLATES.get(key) or tpl) if sample else {}), **(context or {})}
    ctx.setdefault("brand_name", s.get("brand_name"))
    ctx.setdefault("support_email", s.get("support_email"))
    ctx.setdefault("website_url", s.get("website_url"))
    ctx.setdefault("year", datetime.now().year)
    category = tpl.get("category") or "transactional"
    unsub = unsubscribe_url(recipient or "preview@example.com", category, s) if category in NON_TRANSACTIONAL else ""
    ctx.setdefault("unsubscribe_url", unsub)
    subject = " ".join(fill(tpl.get("subject"), ctx).split())
    preheader = " ".join(fill(tpl.get("preheader"), ctx).split())
    body_html, body_text = _render_blocks(tpl.get("blocks") or [], ctx, s, theme)
    full_html = layout(subject, preheader, body_html, s, unsubscribe_url=unsub)
    support = s.get("support_email") or DEFAULT_SETTINGS["support_email"]
    text_parts = [body_text.strip(), "--", f"{s.get('brand_name')} · {s.get('website_url')}", f"Help: {support}"]
    if s.get("postal_address"):
        text_parts.append(s["postal_address"])
    if unsub:
        text_parts.append(f"Unsubscribe: {unsub}")
    return RenderedEmail(
        key=key, subject=subject, html=full_html, text="\n".join(p for p in text_parts if p).strip() + "\n",
        preheader=preheader, category=category, version=int(tpl.get("version") or 0),
        source=tpl.get("source") or "default", unsubscribe_url=unsub,
        warnings=lint(subject, preheader, tpl.get("blocks") or [], category, s),
    )


# --------------------------------------------------------------------------- #
# Deliverability lint (shown in the editor, never blocks a send)
# --------------------------------------------------------------------------- #
SPAM_WORDS = [
    "free money", "act now", "100% free", "risk-free", "risk free", "winner", "you have been selected",
    "click here", "limited time only", "urgent", "guaranteed", "no cost", "cash bonus", "earn $",
    "double your", "100% off", "lowest price", "!!!", "$$$", "buy now", "order now", "congratulations",
]


def lint(subject: str, preheader: str, blocks: list, category: str, s: dict) -> list[str]:
    warnings = []
    if not subject:
        warnings.append("Subject is empty.")
    if len(subject) > 70:
        warnings.append("Subject is longer than 70 characters; inboxes will cut it off.")
    letters = [c for c in subject if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) / len(letters) > 0.6 and len(letters) > 8:
        warnings.append("Subject is mostly CAPITALS, which spam filters penalise.")
    if subject.count("!") > 1:
        warnings.append("Use at most one exclamation mark in the subject.")
    blob = (subject + " " + json.dumps(blocks)).lower()
    hits = sorted({w for w in SPAM_WORDS if w in blob})
    if hits:
        warnings.append("Spam-trigger phrases: " + ", ".join(hits) + ".")
    if not preheader:
        warnings.append("Add preview text so the inbox shows a useful summary.")
    text_blocks = [b for b in blocks if b.get("type") in {"text", "heading", "details", "code", "callout", "list", "table"}]
    images = [b for b in blocks if b.get("type") == "image"]
    if images and len(images) >= len(text_blocks):
        warnings.append("Too image-heavy: add more text than images, and alt text on every image.")
    if any(b.get("type") == "image" and not b.get("alt") for b in blocks):
        warnings.append("An image has no alt text.")
    links = len(re.findall(r"https?://", json.dumps(blocks)))
    if links > 8:
        warnings.append("More than 8 links; keep links few and on your own domain.")
    if re.search(r"https?://(bit\.ly|tinyurl|goo\.gl|t\.co|ow\.ly)", json.dumps(blocks), re.I):
        warnings.append("Avoid URL shorteners; they are a common spam signal.")
    if category in NON_TRANSACTIONAL and not s.get("postal_address"):
        warnings.append("Marketing email needs a postal address in the footer (Sender settings).")
    return warnings


# --------------------------------------------------------------------------- #
# Unsubscribe tokens
# --------------------------------------------------------------------------- #
def _secret() -> bytes:
    raw = os.getenv("EMAIL_UNSUBSCRIBE_SECRET") or os.getenv("SECRET_KEY") or os.getenv("JWT_SECRET_KEY") or "hash-email"
    return raw.encode()


def unsubscribe_token(email: str, category: str) -> str:
    payload = f"{email.strip().lower()}|{category}"
    sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(payload.encode() + b"|" + sig).decode().rstrip("=")


def verify_unsubscribe_token(token: str) -> tuple[str, str] | None:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        email, category, sig = raw.split(b"|", 2)
        expected = hmac.new(_secret(), email + b"|" + category, hashlib.sha256).digest()[:16]
        if hmac.compare_digest(sig, expected):
            return email.decode(), category.decode()
    except Exception:
        return None
    return None


def unsubscribe_url(email: str, category: str, s: dict | None = None) -> str:
    s = s or load_settings()
    base = (s.get("unsubscribe_base_url") or os.getenv("EMAIL_UNSUBSCRIBE_BASE_URL")
            or "https://hfg-onboard.onrender.com/api/email/unsubscribe").rstrip("/")
    return f"{base}?t={quote(unsubscribe_token(email, category))}"


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #
def _sender(s: dict, category: str) -> tuple[str, str]:
    """Returns (From header, Reply-To). Until super admin activates the sender
    settings, the deployment's MAIL_DEFAULT_SENDER keeps working unchanged."""
    cfg = current_app.config if has_app_context() else {}
    env_sender = cfg.get("MAIL_DEFAULT_SENDER") or os.getenv("MAIL_DEFAULT_SENDER") or ""
    if isinstance(env_sender, (tuple, list)):
        env_sender = formataddr((env_sender[0], env_sender[1]))
    name = s.get("from_name") or "Hash For Gamers"
    if s.get("active"):
        addr = s.get("marketing_from_email") if category in NON_TRANSACTIONAL else s.get("from_email")
        addr = addr or s.get("from_email")
        reply = s.get("reply_to") or s.get("support_email") or addr
    else:
        env_name, addr = parseaddr(env_sender)
        addr = addr or DEFAULT_SETTINGS["from_email"]
        name = env_name or name
        reply = s.get("support_email") or addr
    return formataddr((name, addr)), reply


def _normalize(recipients) -> list[str]:
    if isinstance(recipients, str):
        recipients = [recipients]
    out = []
    for r in recipients or []:
        r = str(r or "").strip()
        if r and "@" in r and "\n" not in r and "\r" not in r and r.lower() not in {x.lower() for x in out}:
            out.append(r)
    return out


def build_message(rendered: RenderedEmail, to: str, s: dict, *, reply_to: str | None = None,
                  cc=None, attachments=None) -> EmailMessage:
    from_header, default_reply = _sender(s, rendered.category)
    domain = parseaddr(from_header)[1].split("@")[-1] or "hashforgamers.com"
    # 998-char lines keep List-Unsubscribe as a plain URL (RFC 5322 limit).
    msg = EmailMessage(policy=email_policy.SMTP.clone(max_line_length=998))
    msg["Subject"] = rendered.subject
    msg["From"] = from_header
    msg["To"] = to
    if cc:
        msg["Cc"] = ", ".join(_normalize(cc))
    msg["Reply-To"] = reply_to or default_reply
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(idstring=rendered.key.replace(".", "-"), domain=domain)
    msg["X-Entity-Ref-ID"] = make_msgid(domain=domain).strip("<>")  # stops Gmail threading unrelated OTPs
    msg["X-HFG-Template"] = f"{rendered.key}@v{rendered.version}"
    if rendered.category in NON_TRANSACTIONAL:
        unsub = unsubscribe_url(to, rendered.category, s)
        mailto = f"mailto:{s.get('reply_to') or s.get('support_email')}?subject=unsubscribe"
        msg["List-Unsubscribe"] = f"<{unsub}>, <{mailto}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        msg["Precedence"] = "bulk"
    else:
        msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(rendered.text, cte="quoted-printable")
    msg.add_alternative(rendered.html, subtype="html", cte="quoted-printable")
    for att in attachments or []:
        filename, content_type, data = att
        maintype, _, subtype = (content_type or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename)
    return msg


def _flask_mail():
    """The service's Flask-Mail instance, when it has one. Sending through it
    keeps MAIL_SUPPRESS_SEND, mail.record_messages() and existing test mocks
    working. Services without Flask-Mail (hfg-dashboard) use smtplib."""
    if not has_app_context() or "mail" not in current_app.extensions:
        return None
    import importlib

    for path in ("db.extensions", "app.extension", "app.extensions", "app.extension.extensions"):
        try:
            mod = importlib.import_module(path)
        except Exception:
            continue
        inst = getattr(mod, "mail", None)
        if inst is not None and hasattr(inst, "send"):
            return inst
    return None


def _smtp_send(msg: EmailMessage) -> None:
    cfg = current_app.config
    if cfg.get("MAIL_SUPPRESS_SEND") or cfg.get("TESTING"):
        current_app.extensions.setdefault("hash_mail_outbox", []).append(msg)
        return
    server = cfg.get("MAIL_SERVER")
    if not server:
        raise RuntimeError("MAIL_SERVER is not configured")
    port = int(cfg.get("MAIL_PORT") or 587)
    use_ssl = bool(cfg.get("MAIL_USE_SSL"))
    klass = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    with klass(server, port, timeout=15) as smtp:
        if cfg.get("MAIL_USE_TLS", True) and not use_ssl:
            smtp.starttls(context=ssl.create_default_context())
        if cfg.get("MAIL_USERNAME"):
            smtp.login(cfg["MAIL_USERNAME"], cfg.get("MAIL_PASSWORD") or "")
        smtp.send_message(msg)


def deliver(rendered: RenderedEmail, to: str, s: dict, *, reply_to: str | None = None, cc=None, attachments=None) -> str:
    """Send one rendered email; returns its Message-ID."""
    email_msg = build_message(rendered, to, s, reply_to=reply_to, cc=cc, attachments=attachments)
    fm = _flask_mail()
    if fm is None:
        _smtp_send(email_msg)
        return email_msg["Message-ID"] or ""
    from flask_mail import Message

    skip = {"subject", "from", "to", "cc", "reply-to", "date", "message-id", "mime-version", "content-type", "content-transfer-encoding"}
    extra = {k: str(v) for k, v in email_msg.items() if k.lower() not in skip}
    fmsg = Message(
        subject=rendered.subject, recipients=[to], body=rendered.text, html=rendered.html,
        sender=email_msg["From"], reply_to=email_msg["Reply-To"], cc=_normalize(cc) or None, extra_headers=extra,
    )
    fmsg.msgId = email_msg["Message-ID"]
    for filename, content_type, data in attachments or []:
        fmsg.attach(filename, content_type or "application/octet-stream", data)
    fm.send(fmsg)
    return fmsg.msgId or ""


def send_template(key: str, recipients, context: dict | None = None, *, reply_to: str | None = None,
                  cc=None, attachments=None, raise_errors: bool = False, background: bool = False,
                  override: dict | None = None) -> bool:
    """Render template ``key`` for each recipient and send it. Returns True when
    every recipient was handed to the SMTP server (or intentionally skipped)."""
    to_list = _normalize(recipients)
    if not to_list:
        _log("warning", "hash_mail: no recipients for %s", key)
        return False
    if background and has_app_context():
        app = current_app._get_current_object()

        def run():
            with app.app_context():
                send_template(key, to_list, context, reply_to=reply_to, cc=cc, attachments=attachments,
                              override=override)
        threading.Thread(target=run, daemon=True).start()
        return True

    s = load_settings()
    ok = True
    for to in to_list:
        try:
            rendered = render(key, context, settings=s, recipient=to, override=override)
            if is_suppressed(to, rendered.category):
                _log_send(key, to, "suppressed")
                continue
            message_id = deliver(rendered, to, s, reply_to=reply_to, cc=cc, attachments=attachments)
            _log_send(key, to, "sent", message_id)
            _log("info", "hash_mail: sent %s v%s", key, rendered.version)
        except Exception as exc:
            ok = False
            _log("error", "hash_mail: %s failed: %s", key, exc)
            _log_send(key, to, "failed", error=str(exc))
            if raise_errors:
                raise
    return ok


# --------------------------------------------------------------------------- #
# Plain-text helpers (kept for legacy callers)
# --------------------------------------------------------------------------- #
class _EmailText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in {"style", "script", "title"}:
            self.skip += 1
        if tag in {"p", "div", "tr", "h1", "h2", "h3", "br", "ul", "ol", "table"}:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("\n- ")
        if tag in {"td", "th"}:
            self.parts.append(" | ")
        if tag == "a":
            self.links.append(a.get("href") or "")

    def handle_endtag(self, tag):
        if tag in {"style", "script", "title"}:
            self.skip = max(0, self.skip - 1)
        if tag == "a" and self.links:
            href = self.links.pop()
            if href.startswith(("https://", "http://", "mailto:")):
                self.parts.append(" (" + href.removeprefix("mailto:") + ")")
        if tag in {"p", "div", "tr", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(re.sub(r"\s+", " ", data))


def email_text(content_html: str) -> str:
    parser = _EmailText()
    m = re.search(r"<body[^>]*>(.*)</body>", str(content_html or ""), flags=re.I | re.S)
    parser.feed(m.group(1) if m else str(content_html or ""))
    lines = [re.sub(r"[ \t]+", " ", ln).strip(" |") for ln in "".join(parser.parts).splitlines()]
    return "\n".join(ln for ln in lines if ln)


def wrap_html(subject: str, content_html: str, preview_text: str = "", heading: str | None = None) -> str:
    """Legacy: wrap a pre-built HTML fragment in the standard layout."""
    s = load_settings()
    theme = THEMES.get(s.get("theme") or "dark", THEMES["dark"])
    head = ""
    if heading is not None or subject:
        title = heading if heading is not None else re.sub(r"\s*[|\-·]\s*Hash For Gamers$", "", subject or "", flags=re.I)
        head = f'<h1 style="margin:0 0 16px;font-size:24px;line-height:1.3;color:{theme["heading"]};">{html.escape(title)}</h1>'
    return layout(subject, preview_text or subject, head + str(content_html or ""), s)


# --------------------------------------------------------------------------- #
# DNS health (super admin > Email > Deliverability)
# --------------------------------------------------------------------------- #
def _doh(name: str, rtype: str) -> list[str]:
    import urllib.request

    url = f"https://cloudflare-dns.com/dns-query?name={quote(name)}&type={rtype}"
    req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode())
    return [a.get("data", "").strip('"') for a in data.get("Answer", []) or []]


def dns_health(domain: str = "hashforgamers.com", dkim_selectors: Iterable[str] = ()) -> dict:
    out: dict[str, Any] = {"domain": domain, "checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        txt = _doh(domain, "TXT")
        spf = [t.replace('" "', "") for t in txt if t.lower().startswith("v=spf1")]
        out["spf"] = {"ok": len(spf) == 1, "records": spf,
                      "note": "One SPF record only." if len(spf) > 1 else ("" if spf else "No SPF record.")}
        dmarc = [t for t in _doh("_dmarc." + domain, "TXT") if t.lower().startswith("v=dmarc1")]
        out["dmarc"] = {"ok": bool(dmarc), "records": dmarc}
        out["mx"] = {"ok": bool(_doh(domain, "MX")), "records": _doh(domain, "MX")}
        dkim = {}
        for sel in dkim_selectors:
            sel = sel.strip()
            if sel:
                name = sel if "._domainkey" in sel else f"{sel}._domainkey.{domain}"
                dkim[name] = _doh(name, "CNAME") or _doh(name, "TXT")
        out["dkim"] = {"ok": bool(dkim) and all(dkim.values()), "records": dkim}
    except Exception as exc:
        out["error"] = f"DNS lookup failed: {exc}"
    return out
