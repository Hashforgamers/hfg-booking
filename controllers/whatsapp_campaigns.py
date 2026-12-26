"""One-click WhatsApp campaigns from the Gamers page.

A campaign sends Hash's approved campaign template to a group of gamers. Before anything is
charged, every number is checked: format, duplicates, STOP replies, numbers WhatsApp could
not reach before and gamers who already got an offer from this cafe today. Only numbers
that pass cost a credit, and an undelivered message is still refunded.
"""
import re
import json
import uuid
from flask import Blueprint, request, jsonify, g
from sqlalchemy import text
from db.extensions import db
from services.vendor_access import require_vendor_permission
from services.whatsapp import configured, phone, process_one
from services.whatsapp_billing import credit
from services import whatsapp_catalog as catalog

whatsapp_campaigns = Blueprint('whatsapp_campaigns', __name__)

MAX_RECIPIENTS = 1000
INLINE_DISPATCH = 25
MAX_STATUS_NUMBERS = 5000
SKIP_REASONS = {
    'invalid': 'Not a valid mobile number',
    'duplicate': 'Listed more than once',
    'opted_out': 'Stopped WhatsApp messages',
    'undeliverable': 'Not on WhatsApp',
    'recent': 'Already got an offer from you in the last 24 hours',
}


@whatsapp_campaigns.after_request
def no_cache(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


def mobile(value):
    """Stricter than phone(): rejects numbers that cannot be a real mobile, before a credit is spent."""
    digits = re.sub(r'\D', '', str(value or ''))
    if len(digits) == 10 and digits[0] not in '6789':
        raise ValueError('Indian mobile numbers start with 6, 7, 8 or 9.')
    number = phone(value)
    if number.startswith('91') and not re.fullmatch(r'91[6-9][0-9]{9}', number):
        raise ValueError('Indian mobile numbers have 10 digits and start with 6, 7, 8 or 9.')
    local = number[-10:]
    if len(set(local)) <= 2 or local in ('1234567890', '0123456789'):
        raise ValueError('This looks like a placeholder number.')
    return number


def stopped(numbers):
    """Replied STOP, or switched off offers inside WhatsApp (Meta code 131050)."""
    return {r[0] for r in db.session.execute(text("""SELECT recipient FROM whatsapp_optouts WHERE recipient = ANY(:numbers)
        UNION SELECT recipient FROM whatsapp_outbox o WHERE recipient = ANY(:numbers) AND status='failed' AND error LIKE '%(Meta code 131050)'
            AND NOT EXISTS (SELECT 1 FROM whatsapp_outbox later WHERE later.recipient=o.recipient AND later.purpose='promotions'
                AND later.status IN ('delivered','read') AND later.created_at>o.created_at)"""), {'numbers': numbers})}


def unreachable(numbers):
    return {r[0] for r in db.session.execute(text(
        'SELECT recipient FROM whatsapp_undeliverable WHERE recipient = ANY(:numbers)'), {'numbers': numbers})}


def check_audience(vendor_id, recipients):
    """Splits recipients into those who will receive the message and those skipped, with reasons."""
    if not isinstance(recipients, list) or not recipients:
        raise ValueError('Choose at least one gamer.')
    if len(recipients) > MAX_RECIPIENTS:
        raise ValueError(f'A campaign can reach up to {MAX_RECIPIENTS} gamers at a time.')
    skipped = {key: [] for key in SKIP_REASONS}
    ok, seen = [], set()
    for row in recipients:
        row = row if isinstance(row, dict) else {'phone': row}
        raw = str(row.get('phone') or '')[:30]
        name = catalog.clean_text(str(row.get('name') or '')[:60], 60)
        try:
            number = mobile(raw)
        except ValueError:
            skipped['invalid'].append({'phone': raw, 'name': name})
            continue
        if number in seen:
            skipped['duplicate'].append({'phone': raw, 'name': name})
            continue
        seen.add(number)
        ok.append({'phone': number, 'name': name})
    if ok:
        numbers = [r['phone'] for r in ok]
        params = {'v': vendor_id, 'numbers': numbers}
        opted, dead = stopped(numbers), unreachable(numbers)
        recent = {r[0] for r in db.session.execute(text(
            """SELECT DISTINCT recipient FROM whatsapp_outbox WHERE vendor_id=:v AND purpose='promotions'
               AND recipient = ANY(:numbers) AND created_at > now() - interval '24 hours' AND status NOT IN ('failed','suppressed')"""), params)}
        keep = []
        for r in ok:
            reason = 'opted_out' if r['phone'] in opted else 'undeliverable' if r['phone'] in dead else 'recent' if r['phone'] in recent else None
            if reason:
                skipped[reason].append({'phone': '••••' + r['phone'][-4:], 'name': r['name']})
            else:
                keep.append(r)
        ok = keep
    return ok, skipped


def summary(vendor_id, ok, skipped):
    balance = db.session.execute(text('SELECT credits FROM whatsapp_wallet WHERE vendor_id=:v'), {'v': vendor_id}).scalar() or 0
    return dict(total=len(ok) + sum(len(v) for v in skipped.values()), will_send=len(ok), credits_needed=len(ok), credits=balance,
                skipped=[dict(reason=key, label=SKIP_REASONS[key], count=len(rows), examples=rows[:5]) for key, rows in skipped.items() if rows])


def build_message(vendor_id, body):
    item = catalog.entry('campaign')
    note = catalog.clean_text(body.get('message'), 300)
    if len(note) < 3:
        raise ValueError('Write your offer first.')
    cafe = db.session.execute(text('SELECT cafe_name FROM vendors WHERE id=:v'), {'v': vendor_id}).scalar() or 'your cafe'
    from services.whatsapp_automation import cafe_booking_url
    return item, note, cafe, cafe_booking_url(vendor_id, None, cafe)


@whatsapp_campaigns.post('/vendor/<int:vendor_id>/whatsapp/campaigns/check')
@require_vendor_permission('account.manage')
def check_campaign(vendor_id):
    """Free number check: nothing is sent or charged."""
    body = request.get_json(silent=True) or {}
    try:
        ok, skipped = check_audience(vendor_id, body.get('recipients'))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(summary(vendor_id, ok, skipped))


@whatsapp_campaigns.post('/vendor/<int:vendor_id>/whatsapp/numbers')
@require_vendor_permission('booking.manage', 'account.manage')
def number_status(vendor_id):
    """What Hash knows about each number, from messages already sent. Meta offers no lookup without sending."""
    phones = (request.get_json(silent=True) or {}).get('phones')
    if not isinstance(phones, list) or len(phones) > MAX_STATUS_NUMBERS or any(not isinstance(p, str) for p in phones):
        return jsonify(error=f'Send up to {MAX_STATUS_NUMBERS} phone numbers.'), 400
    result, known = {}, {}
    for raw in phones:
        try:
            known[raw] = mobile(raw)
        except ValueError:
            result[raw] = 'invalid'
    numbers = list(set(known.values()))
    opted, dead = stopped(numbers), unreachable(numbers)
    reached = {r[0] for r in db.session.execute(text(
        "SELECT DISTINCT recipient FROM whatsapp_outbox WHERE recipient = ANY(:numbers) AND status IN ('delivered','read')"), {'numbers': numbers})}
    for raw, number in known.items():
        result[raw] = 'stopped' if number in opted else 'unreachable' if number in dead else 'valid' if number in reached else 'unknown'
    from services.whatsapp_automation import preferences
    balance = db.session.execute(text('SELECT credits FROM whatsapp_wallet WHERE vendor_id=:v'), {'v': vendor_id}).scalar() or 0
    # Whether a booking made now would get a confirmation. The desk form tells staff why when it would not.
    blocked = ('setup' if not configured() or not catalog.ready('confirmation')
               else 'switched_off' if not preferences(vendor_id)['confirmations'] else 'no_messages' if balance <= 0 else None)
    return jsonify(numbers=result, confirmations=blocked is None, confirmations_blocked=blocked)


@whatsapp_campaigns.get('/vendor/<int:vendor_id>/whatsapp/campaigns')
@require_vendor_permission('account.manage')
def list_campaigns(vendor_id):
    rows = db.session.execute(text("""SELECT c.id,c.name,c.message,c.audience,c.total,c.queued,c.created_at,
            count(o.id) FILTER(WHERE o.status IN ('sent','delivered','read')) AS sent,
            count(o.id) FILTER(WHERE o.status IN ('delivered','read')) AS delivered,
            count(o.id) FILTER(WHERE o.status='read') AS read,
            count(o.id) FILTER(WHERE o.status IN ('failed','suppressed')) AS failed
        FROM whatsapp_campaigns c LEFT JOIN whatsapp_outbox o ON o.campaign_id=c.id
        WHERE c.vendor_id=:v GROUP BY c.id ORDER BY c.created_at DESC LIMIT 20"""), {'v': vendor_id}).mappings().all()
    return jsonify(campaigns=[dict(r, id=str(r['id']), created_at=r['created_at'].isoformat()) for r in rows],
                   presets=catalog.CAMPAIGN_PRESETS)


@whatsapp_campaigns.post('/vendor/<int:vendor_id>/whatsapp/campaigns')
@require_vendor_permission('account.manage')
def send_campaign(vendor_id):
    if not configured():
        return jsonify(error='WhatsApp is being set up by Hash. You will be able to send campaigns shortly.'), 503
    if not catalog.ready('campaign'):
        return jsonify(error='Hash is finishing approval for campaign messages. Please try again shortly.'), 409
    body = request.get_json(silent=True) or {}
    from services.whatsapp_automation import preferences
    try:
        campaign_id = str(uuid.UUID(str(body.get('idempotency_key'))))
        if body.get('consent') is not True:
            raise ValueError('Confirm that these gamers agreed to receive offers from you.')
        name = catalog.clean_text(body.get('name') or 'Campaign', 80) or 'Campaign'
        audience = catalog.clean_text(body.get('audience') or '', 80)
        item, note, cafe, url = build_message(vendor_id, body)
    except (ValueError, TypeError) as error:
        return jsonify(error=str(error)), 400
    existing = db.session.execute(text('SELECT vendor_id,total,queued FROM whatsapp_campaigns WHERE id=:id'), {'id': campaign_id}).first()
    if existing:
        if existing[0] != vendor_id:
            return jsonify(error='Campaign key is already in use.'), 409
        return jsonify(id=campaign_id, total=existing[1], queued=existing[2], already_sent=True), 200
    # One campaign at a time per cafe, so the credit check below cannot race.
    db.session.execute(text('SELECT id FROM vendors WHERE id=:v FOR UPDATE'), {'v': vendor_id})
    try:
        ok, skipped = check_audience(vendor_id, body.get('recipients'))
    except ValueError as error:
        db.session.rollback()
        return jsonify(error=str(error)), 400
    if not ok:
        db.session.rollback()
        return jsonify(error='None of these numbers can receive WhatsApp messages right now.', **summary(vendor_id, ok, skipped)), 409
    balance = db.session.execute(text('SELECT credits FROM whatsapp_wallet WHERE vendor_id=:v'), {'v': vendor_id}).scalar() or 0
    if balance < len(ok):
        db.session.rollback()
        return jsonify(error=f'This campaign needs {len(ok)} credits and you have {balance}. Top up or choose fewer gamers.',
                       **summary(vendor_id, ok, skipped)), 402
    if not preferences(vendor_id)['promotions']:
        # Sending a campaign is the cafe switching offers on.
        from services.whatsapp_automation import ensure_settings
        ensure_settings(vendor_id)
        db.session.execute(text("""UPDATE whatsapp_cafe_settings SET preferences=preferences||jsonb_build_object('promotions',true),updated_at=now()
            WHERE vendor_id=:v"""), {'v': vendor_id})
    actor = str((g.vendor_claims.get('staff') or {}).get('id') or 'owner')
    consent_note = 'Cafe confirmed offer consent when sending campaign "' + name + '" (Hash dashboard).'
    db.session.execute(text("""INSERT INTO whatsapp_campaigns(id,vendor_id,name,message,audience,total,queued,skipped,actor)
        VALUES(:id,:v,:n,:m,:a,:t,:q,CAST(:s AS jsonb),:actor)"""),
        dict(id=campaign_id, v=vendor_id, n=name, m=note, a=audience, t=len(ok) + sum(len(v) for v in skipped.values()), q=len(ok),
             s=json.dumps({k: len(v) for k, v in skipped.items()}), actor=actor))
    for r in ok:
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f'hfg-whatsapp:campaign:{campaign_id}:{r["phone"]}'))
        tokens = {'customer': (r['name'].split(' ')[0] if r['name'] else '') or 'Gamer', 'cafe': cafe, 'message': note, 'booking_url': url,
                  'booking_path': catalog.booking_path(vendor_id, cafe)}
        values = [tokens.get(f, '') for f in item['fields']]
        db.session.execute(text('''INSERT INTO whatsapp_contacts(vendor_id,recipient,service_consent,marketing_consent,consent_note)
            VALUES(:v,:p,true,true,:n) ON CONFLICT(vendor_id,recipient) DO UPDATE SET marketing_consent=true,consent_note=:n,updated_at=now()'''),
            {'v': vendor_id, 'p': r['phone'], 'n': consent_note})
        credit(vendor_id, -1, 'send:' + message_id)
        db.session.execute(text('''INSERT INTO whatsapp_outbox(id,vendor_id,recipient,template,language,parameters,consent_note,actor,purpose,campaign_id)
            VALUES(:id,:v,:p,:t,:l,CAST(:params AS jsonb),:note,:actor,'promotions',:c)'''),
            dict(id=message_id, v=vendor_id, p=r['phone'], t=item['template'], l=item['language'], params=json.dumps(values),
                 note=consent_note, actor=actor, c=campaign_id))
    db.session.commit()
    # Start sending now; the every-minute dispatcher sends the rest.
    for _ in range(min(len(ok), INLINE_DISPATCH)):
        if not process_one():
            break
    return jsonify(id=campaign_id, queued=len(ok), **summary(vendor_id, [], skipped)), 202
