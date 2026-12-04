"""Legacy helpers kept for older call sites. New code: use services.hash_mail.

Everything here now goes through the shared Hash email layout, so even
untouched senders get the standard hashforgamers.com branding and footer.
"""
import html
import re

from .hash_mail import DEFAULT_LOGO as DEFAULT_HASH_LOGO  # noqa: F401  (kept for imports)
from .hash_mail import email_text, wrap_html


def build_hfg_email_html(subject: str, content_html: str = "", preview_text: str = "", *, heading=None, body_text=None) -> str:
    if body_text is not None:
        content_html = "".join(
            '<p style="margin:0 0 16px;font-size:15px;line-height:1.65;">' + html.escape(part).replace("\n", "<br />") + "</p>"
            for part in str(body_text).split("\n\n")
        )
    m = re.search(r"<body[^>]*>(.*)</body>", str(content_html or ""), flags=re.I | re.S)
    return wrap_html(subject or "Hash For Gamers", m.group(1) if m else content_html, preview_text or subject, heading)


__all__ = ["build_hfg_email_html", "email_text", "DEFAULT_HASH_LOGO"]
