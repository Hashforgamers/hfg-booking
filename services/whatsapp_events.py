"""Automatic WhatsApp messages for cancellations, bills, memberships and credit dues.

Like booking confirmations, these read saved records on each dispatcher run instead of hooking
into every screen, so desk, app and kiosk activity are all covered. Each message has a fixed key
and is sent once. Only recent events count, so switching a message on never messages old customers.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import current_app
from sqlalchemy import text
from db.extensions import db
from services.cafe_names import CAFE_NAME
from services import whatsapp_catalog as catalog
from services.booking_details import PAID, payment_label
from services.credit_workflow import amount_due
from services.whatsapp import configured, phone, service_allowed
from services.whatsapp_automation import FIRST_PART, enqueue, preferences, template_for

IST = ZoneInfo('Asia/Kolkata')
RECENT = 'interval \'2 hours\''
NOTE = 'Customer of this cafe on Hash; service updates are covered by the Hash booking terms.'
# Notices that are not a reply to something the gamer just did wait for polite hours.
DAYTIME = range(10, 20)
CONTACT = '''LEFT JOIN LATERAL (SELECT phone FROM contact_info WHERE parent_type='user' AND parent_id=u.id
             AND phone IS NOT NULL LIMIT 1) ci ON true'''


def cancellations(vendor, now):
    # A transaction exists only once a booking was really placed, so abandoned checkouts stay silent.
    rows = db.session.execute(text(f'''SELECT DISTINCT ON (b.id) b.id,u.name,ci.phone,t.booked_date,
            COALESCE(b.custom_start_time,s.start_time) AS start_time
        FROM bookings b JOIN available_games a ON a.id=b.game_id JOIN users u ON u.id=b.user_id {CONTACT}
        JOIN transactions t ON t.booking_id=b.id AND t.vendor_id=a.vendor_id AND t.amount>=0
        LEFT JOIN slots s ON s.id=b.slot_id
        WHERE a.vendor_id=:v AND b.status='cancelled' AND b.updated_at>now()-{RECENT} AND {FIRST_PART}
        ORDER BY b.id,t.id'''), {'v': vendor}).mappings().all()
    for row in rows:
        if not row['start_time']:
            continue
        start = datetime.combine(row['booked_date'], row['start_time'])
        if start > now:
            yield 'cancellation', row['id'], row, dict(
                booking_id=str(row['id']), date=catalog.format_date(start), time=catalog.format_time(start))


def bills(vendor, now):
    """One bill per visit, once its last slot has ended and nothing is left to pay."""
    rows = db.session.execute(text('''SELECT b.id,b.user_id,b.game_id,b.created_at,u.name,ci.phone,t.booked_date,
            COALESCE(b.custom_start_time,s.start_time) AS start_time,COALESCE(b.custom_end_time,s.end_time) AS end_time,
            t.total,t.unpaid,t.methods,t.last_payment
        FROM bookings b JOIN available_games a ON a.id=b.game_id JOIN users u ON u.id=b.user_id ''' + CONTACT + '''
        JOIN LATERAL (SELECT min(booked_date) AS booked_date,sum(COALESCE(NULLIF(total_with_tax,0),amount)) AS total,
                count(*) FILTER(WHERE amount>0 AND lower(COALESCE(settlement_status,'')) <> ALL(:paid)) AS unpaid,
                array_agg(COALESCE(NULLIF(payment_use_case,''),mode_of_payment) ORDER BY id) FILTER(WHERE amount>0) AS methods,
                max(GREATEST(created_at,updated_at)) AS last_payment
            FROM transactions WHERE booking_id=b.id AND vendor_id=a.vendor_id) t ON t.booked_date IS NOT NULL
        LEFT JOIN slots s ON s.id=b.slot_id
        WHERE a.vendor_id=:v AND b.status IN ('confirmed','checked_in','completed')
          AND t.booked_date BETWEEN :from_day AND :to_day'''),
        {'v': vendor, 'paid': list(PAID), 'from_day': now.date() - timedelta(days=1), 'to_day': now.date()}).mappings().all()
    parts = []
    for row in rows:
        if not row['start_time'] or not row['end_time']:
            continue
        start, end = (datetime.combine(row['booked_date'], row[k]) for k in ('start_time', 'end_time'))
        parts.append(dict(row, start=start, end=end if end > start else end + timedelta(days=1)))
    visits = []
    for part in sorted(parts, key=lambda p: (p['start'], p['id'])):
        visit = next((v for v in visits if v[-1]['end'] == part['start'] and v[-1]['user_id'] == part['user_id']
                      and v[-1]['game_id'] == part['game_id']
                      and abs(v[-1]['created_at'] - part['created_at']) <= timedelta(minutes=1)), None)
        visit.append(part) if visit else visits.append([part])
    for visit in visits:
        first, last = visit[0], visit[-1]
        # Transaction times are saved in UTC without a zone.
        paid_at = max(p['last_payment'] for p in visit).replace(tzinfo=ZoneInfo('UTC')).astimezone(IST).replace(tzinfo=None)
        total = sum(float(p['total'] or 0) for p in visit)
        closed = max(last['end'], paid_at)
        if last['end'] > now or closed < now - timedelta(hours=2) or total <= 0 or any(p['unpaid'] for p in visit):
            continue
        methods = dict.fromkeys(payment_label(m) for p in visit for m in p['methods'] or [])
        yield 'invoice', first['id'], first, {
            'booking_id': str(first['id']), 'amount': catalog.format_money(total), 'payment': ' + '.join(methods),
            'date and time': f"{catalog.format_date(first['start'])}, {catalog.format_time(first['start'])} to {catalog.format_time(last['end'])}"}


MEMBERSHIPS = f'''SELECT 'membership:'||m.id AS ref,u.name,ci.phone,m.plan->>'name' AS plan,m.starts_on,m.ends_on,m.price AS amount
    FROM gamer_memberships m JOIN users u ON u.id=m.user_id {CONTACT} WHERE m.vendor_id=:v AND m.status='active' '''
PASSES = f'''SELECT 'pass:'||p.id AS ref,u.name,ci.phone,c.name AS plan,COALESCE(p.valid_from,p.purchased_at::date) AS starts_on,
        p.valid_to AS ends_on,c.price AS amount
    FROM user_passes p JOIN cafe_passes c ON c.id=p.cafe_pass_id JOIN users u ON u.id=p.user_id {CONTACT}
    WHERE c.vendor_id=:v AND p.is_active AND p.valid_to IS NOT NULL '''


def memberships(vendor, now):
    # Pass purchase times are saved in UTC without a zone.
    rows = db.session.execute(text(f'''{MEMBERSHIPS} AND m.created_at>now()-{RECENT}
        UNION ALL {PASSES} AND p.purchased_at>(now() AT TIME ZONE 'UTC')-{RECENT}'''), {'v': vendor}).mappings().all()
    for row in rows:
        yield 'membership', row['ref'], row, dict(plan=row['plan'], valid_until=catalog.format_date(row['ends_on']),
                                                  amount=catalog.format_money(row['amount']))
    if now.hour not in DAYTIME:
        return
    # A plan of a week or less would get its notice right after purchase, and a renewed member needs none.
    rows = db.session.execute(text(f'''{MEMBERSHIPS} AND m.ends_on BETWEEN :today AND :soon AND m.ends_on-m.starts_on>7
            AND NOT EXISTS (SELECT 1 FROM gamer_memberships n WHERE n.vendor_id=m.vendor_id AND n.user_id=m.user_id
                AND n.status='active' AND n.ends_on>m.ends_on)
        UNION ALL {PASSES} AND p.valid_to BETWEEN :today AND :soon AND p.valid_to-COALESCE(p.valid_from,p.purchased_at::date)>7'''),
        {'v': vendor, 'today': now.date(), 'soon': now.date() + timedelta(days=3)}).mappings().all()
    for row in rows:
        yield 'membership_expiry', row['ref'], row, dict(plan=row['plan'], valid_until=catalog.format_date(row['ends_on']))


def credit_dues(vendor, now):
    if now.hour not in DAYTIME:
        return
    today = now.date()
    accounts = db.session.execute(text(f'''SELECT m.id,m.outstanding_amount,COALESCE(NULLIF(m.customer_name,''),u.name) AS name,
            COALESCE(NULLIF(m.whatsapp_number,''),NULLIF(m.phone_number,''),ci.phone) AS phone
        FROM monthly_credit_accounts m JOIN users u ON u.id=m.user_id {CONTACT}
        WHERE m.vendor_id=:v AND m.is_active AND m.outstanding_amount>0 AND EXISTS (SELECT 1 FROM monthly_credit_ledgers l
            WHERE l.account_id=m.id AND l.entry_type='charge' AND l.due_date=:today)'''), {'v': vendor, 'today': today}).mappings().all()
    for row in accounts:
        entries = db.session.execute(text('SELECT entry_type,amount,due_date FROM monthly_credit_ledgers WHERE account_id=:a'),
                                     {'a': row['id']}).all()
        due = amount_due(entries, row['outstanding_amount'], today)
        if due > 0:
            yield 'credit_due', f"{row['id']}:{today}", row, dict(amount=catalog.format_money(due), due_date=catalog.format_date(today))


SOURCES = {'cancellations': cancellations, 'invoices': bills, 'memberships': memberships, 'credit_dues': credit_dues}


def automate_events():
    if not configured():
        return
    cafes = db.session.execute(text(f'''SELECT s.vendor_id,{CAFE_NAME} FROM whatsapp_cafe_settings s JOIN vendors v ON v.id=s.vendor_id
        JOIN whatsapp_wallet w ON w.vendor_id=s.vendor_id AND w.credits>0''')).all()
    status_rows = catalog.statuses()
    now = datetime.now(IST).replace(tzinfo=None)
    for vendor, cafe in cafes:
        prefs = preferences(vendor)
        for purpose, source in SOURCES.items():
            if not prefs[purpose]:
                continue
            try:
                for kind, ref, person, tokens in list(source(vendor, now)):
                    send(vendor, cafe, purpose, kind, ref, person, tokens, prefs, status_rows)
                db.session.commit()
            except Exception as error:
                # One cafe's data problem must not hold back other cafes or queued messages.
                db.session.rollback()
                current_app.logger.warning('WhatsApp %s check failed for cafe %s: %s', purpose, vendor, type(error).__name__)


def send(vendor, cafe, purpose, kind, ref, person, tokens, prefs, status_rows):
    template = template_for(kind, prefs, status_rows)
    try:
        recipient = phone(person['phone'])
    except ValueError:
        return
    if not template or not service_allowed(vendor, recipient, 'automation'):
        return
    tokens = dict(tokens, cafe=cafe, customer=(person['name'] or '').strip().split(' ')[0] or 'Gamer')
    values = [str(tokens.get(f) or '') for f in template['fields']]
    if all(values):
        enqueue(vendor, recipient, template, values, f'{kind}:{vendor}:{ref}', NOTE, purpose=purpose,
                expires_at=datetime.now(IST) + timedelta(hours=12))
