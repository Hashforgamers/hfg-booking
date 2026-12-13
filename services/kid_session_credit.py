"""Kid (cafe-managed) PC-session dues on the Gamer credit page.

hfg-dashboard posts a charge to the kid's monthly-credit account when a kid
session ends with money owed, and records each link in
``kid_session_credit_links`` (session, station, time, open amount). The kiosk
session stays the source of truth: those dues are collected through the
dashboard service's session settle endpoint, which clears the session and this
account together. This module only reads the links, so the Gamer credit page
can label kid-session dues and the month-end settle never takes money for
them a second time.
"""
from sqlalchemy import text

from db.extensions import db

_OPEN = text("""
    SELECT user_id, session_id, station, console_id, started_at, ended_at,
           charged_paise, settled_paise, reversed_paise, over_limit, created_at
    FROM kid_session_credit_links
    WHERE vendor_id = :vendor_id AND status = 'open' {user_filter}
    ORDER BY created_at DESC
    LIMIT 500
""")


def _stamp(value):
    return value.isoformat() + 'Z' if value else None


def open_kid_sessions(vendor_id, user_id=None):
    """Open kid-session dues for one cafe (optionally one gamer). Empty when the
    links table is not migrated yet, so the Gamer credit page keeps working."""
    sql = text(_OPEN.text.replace('{user_filter}', 'AND user_id = :user_id' if user_id is not None else ''))
    params = {'vendor_id': int(vendor_id)}
    if user_id is not None:
        params['user_id'] = int(user_id)
    try:
        with db.session.begin_nested():
            rows = db.session.execute(sql, params).mappings().all()
    except Exception:
        return []
    out = []
    for r in rows:
        open_paise = max(0, int(r['charged_paise'] or 0) - int(r['settled_paise'] or 0) - int(r['reversed_paise'] or 0))
        if not open_paise:
            continue
        out.append(dict(user_id=r['user_id'], session_id=r['session_id'], station=r['station'],
                        console_id=r['console_id'], started_at=_stamp(r['started_at']), ended_at=_stamp(r['ended_at']),
                        open_paise=open_paise, open_amount=round(open_paise / 100.0, 2),
                        over_limit=bool(r['over_limit']), created_at=_stamp(r['created_at'])))
    return out


def kid_due_by_user(vendor_id):
    totals = {}
    for item in open_kid_sessions(vendor_id):
        totals[item['user_id']] = round(totals.get(item['user_id'], 0) + item['open_amount'], 2)
    return totals


def settlement_cap(outstanding, kid_due):
    """What a month-end settlement may take: the balance minus kid-session dues,
    which are collected on their own session so both books stay in step."""
    return round(max(0.0, float(outstanding or 0) - float(kid_due or 0)), 2)
