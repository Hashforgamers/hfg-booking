"""WhatsApp messages included in a cafe's Hash plan.

The dashboard service saves `whatsapp_messages` (a number per month) in the terms a cafe bought.
Each paid month the dispatcher adds that number to the cafe's normal message balance. Unused
messages stay in the balance. A cafe that upgrades mid-month only receives the difference.
"""
from calendar import monthrange
from datetime import datetime, timezone
from flask import current_app
from sqlalchemy import text
from db.extensions import db
from services.whatsapp_automation import ensure_settings
from services.whatsapp_billing import credit

# current_period_end can include unpaid retry days while an automatic payment is failing, so the
# saved paid_through decides whether the month is paid.
PAID_PLANS = text("""SELECT * FROM (
    SELECT id,vendor_id,CAST(commercial_terms->>'whatsapp_messages' AS integer) AS included,
        COALESCE(CAST(commercial_terms->>'cycle_start' AS timestamptz),current_period_start) AS anchor,
        COALESCE(CAST(commercial_terms->>'paid_through' AS timestamptz),current_period_end) AS paid_through
    FROM subscriptions WHERE status::text IN ('active','trialing','past_due')
    AND current_period_start<=now() AND current_period_end>now()) plans
    WHERE included>0 AND paid_through>now()""")


def add_months(value, months):
    year, month = divmod(value.year * 12 + value.month - 1 + months, 12)
    return value.replace(year=year, month=month + 1, day=min(value.day, monthrange(year, month + 1)[1]))


def month_start(anchor, now):
    """Start of the plan month that contains now. The anchor may lie ahead after an early renewal."""
    anchor = anchor.astimezone(timezone.utc)
    months = (now.year - anchor.year) * 12 + now.month - anchor.month
    start = add_months(anchor, months)
    return start if start <= now else add_months(anchor, months - 1)


def grant(plan, now):
    vendor, included = plan['vendor_id'], plan['included']
    start = month_start(plan['anchor'], now)
    given = db.session.execute(text("""SELECT COALESCE(sum(delta),0) FROM whatsapp_credit_ledger
        WHERE vendor_id=:v AND reference LIKE 'plan:%' AND created_at>=:start"""), {'v': vendor, 'start': start}).scalar()
    missing = included - int(given)
    if missing <= 0:
        return
    credit(vendor, missing, f"plan:{plan['id']}:{start:%Y%m%d}:{included}")
    ensure_settings(vendor)


def grant_plan_messages():
    """Add this month's included messages for every cafe on a paid-up plan. Safe to run repeatedly."""
    now = datetime.now(timezone.utc)
    try:
        plans = [dict(row) for row in db.session.execute(PAID_PLANS).mappings()]
    except Exception:
        db.session.rollback()
        current_app.logger.exception('WhatsApp plan messages could not be read')
        return
    for plan in plans:
        try:
            grant(plan, now)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('WhatsApp plan messages failed for cafe %s', plan['vendor_id'])
