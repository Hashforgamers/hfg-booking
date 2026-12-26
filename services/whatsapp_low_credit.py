"""Tells a cafe when its prepaid WhatsApp messages are running low or have run out.

The dashboard bell reads low_message_alert(); the dispatcher emails the owner once per level
after each top-up. A cafe that never had messages is not alerted.
"""
from flask import current_app
from sqlalchemy import text
from db.extensions import db
from services.cafe_names import CAFE_NAME
from services.whatsapp import configured, settings
from services.whatsapp_billing import pack_size

LOW_BALANCE = 20
LOW_DAYS = 3
TOP_UP_PATH = '/account?section=notification-preferences&topup=1'

# Offers go out in bulk, so only everyday messages count towards the daily pace. Refunds are not top-ups.
BALANCES = """SELECT w.vendor_id,w.credits,top_up.last AS topped_up_at,
        COALESCE(used.total,0)/GREATEST(1,LEAST(7,EXTRACT(EPOCH FROM now()-top_up.first)/86400.0)) AS per_day
    FROM whatsapp_wallet w
    JOIN LATERAL (SELECT min(created_at) AS first,max(created_at) AS last FROM whatsapp_credit_ledger
        WHERE vendor_id=w.vendor_id AND delta>0 AND reference NOT LIKE 'refund:%') top_up ON top_up.last IS NOT NULL
    LEFT JOIN LATERAL (SELECT count(*) AS total FROM whatsapp_outbox
        WHERE vendor_id=w.vendor_id AND campaign_id IS NULL AND created_at>now()-interval '7 days'
          AND status NOT IN ('failed','suppressed')) used ON true"""


def alert_for(row, config):
    credits, per_day = row['credits'], float(row['per_day'] or 0)
    if credits > 0 and credits >= LOW_BALANCE and credits >= per_day * LOW_DAYS:
        return None
    return dict(level='low' if credits > 0 else 'out', credits=credits,
                days_left=max(1, int(credits / per_day)) if credits > 0 and per_day >= 1 else None,
                pack_size=pack_size(config), pack_price_paise=int(config.get('PACK_PRICE_PAISE') or 0),
                since=row['topped_up_at'].isoformat())


def low_message_alert(vendor_id):
    if not configured():
        return None
    row = db.session.execute(text(BALANCES + ' WHERE w.vendor_id=:v'), {'v': vendor_id}).mappings().first()
    return alert_for(row, settings()) if row else None


def claim_email(vendor_id, level, topped_up_at):
    """True once per level after each top-up. A refund after running out does not bring back the low email."""
    names = [f'low_messages:{vendor_id}:{level}'] + ([f'low_messages:{vendor_id}:out'] if level == 'low' else [])
    if db.session.execute(text('SELECT 1 FROM whatsapp_provider_checks WHERE name = ANY(:names) AND observed_at>=:since'),
                          {'names': names, 'since': topped_up_at}).first():
        return False
    claimed = db.session.execute(text("""INSERT INTO whatsapp_provider_checks(name) VALUES(:name)
        ON CONFLICT(name) DO UPDATE SET observed_at=now() WHERE whatsapp_provider_checks.observed_at<:since RETURNING name"""),
        {'name': names[0], 'since': topped_up_at}).first()
    db.session.commit()
    return bool(claimed)


def email_owner(vendor_id, alert):
    from services.hash_mail import send_template
    cafe = db.session.execute(text(f"""SELECT {CAFE_NAME} AS cafe_name,(SELECT c.email FROM contact_info c WHERE c.parent_id=v.id
        AND c.parent_type='vendor' AND COALESCE(c.email,'')<>'' LIMIT 1) AS email FROM vendors v WHERE v.id=:v"""),
        {'v': vendor_id}).mappings().first()
    db.session.commit()  # never hold a transaction open while the mail server answers
    if not cafe or not cafe['email']:
        return
    base = (current_app.config.get('HASH_DASHBOARD_URL') or 'https://dashboard.hashforgamers.com').rstrip('/')
    price = f"₹{alert['pack_price_paise'] / 100:,.2f}".replace('.00', '')
    send_template('cafe.whatsapp_low' if alert['level'] == 'low' else 'cafe.whatsapp_out', [cafe['email']], {
        'cafe_name': cafe['cafe_name'] or 'your cafe', 'messages_left': str(alert['credits']),
        'days_left': f"about {alert['days_left']} day{'' if alert['days_left'] == 1 else 's'}" if alert['days_left'] else '',
        'pack': f"{alert['pack_size']:,} messages for {price}", 'top_up_url': base + TOP_UP_PATH})


def send_low_message_emails():
    """Dispatcher step. A problem here never stops queued WhatsApp messages."""
    from utils.demo_mode import side_effects_blocked
    try:
        config = settings()
        if not configured() or int(config.get('PACK_PRICE_PAISE') or 0) <= 0:
            return
        rows = [dict(r) for r in db.session.execute(text(BALANCES)).mappings()]
        db.session.commit()
        for row in rows:
            alert = alert_for(row, config)
            if alert and not side_effects_blocked(row['vendor_id']) and claim_email(row['vendor_id'], alert['level'], row['topped_up_at']):
                email_owner(row['vendor_id'], alert)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Low WhatsApp message emails failed')
