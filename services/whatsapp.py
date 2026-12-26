"""Single HFG sender. Durable outbox; no browser access to Meta credentials."""
import os
import re
import json
import hmac
import hashlib
import requests
from sqlalchemy import text
from db.extensions import db


def settings():
    from services.whatsapp_billing import read_config
    values = {key: os.getenv('WHATSAPP_' + key, '') for key in
            ('ENABLED','PHONE_NUMBER_ID','ACCESS_TOKEN','APP_SECRET','VERIFY_TOKEN','API_VERSION','TEMPLATES','PACK_PRICE_PAISE','PACK_SIZE','PAYMENT_WEBHOOK_SECRET','WABA_ID','CATALOG','BOOKING_CONSENT','DISPLAY_PHONE')}
    values.update(read_config())
    return values


def configured():
    c = settings()
    return c['ENABLED'].lower() == 'true' and all(c[k] for k in
        ('PHONE_NUMBER_ID','ACCESS_TOKEN','APP_SECRET','VERIFY_TOKEN','API_VERSION'))


def templates():
    # Explicit allowlist: [{name, language, fields: [label,...]}]. No arbitrary templates.
    rows = json.loads(settings()['TEMPLATES'] or '[]')
    if not isinstance(rows, list):
        raise ValueError('Invalid WhatsApp template configuration')
    for row in rows:
        if not re.fullmatch(r'[a-z0-9_]+', row['name']) or not re.fullmatch(r'[a-zA-Z_]+', row['language']):
            raise ValueError('Invalid WhatsApp template configuration')
        if not isinstance(row['fields'], list) or any(not isinstance(f,str) for f in row['fields']):
            raise ValueError('Invalid template fields')
    return rows


def phone(value):
    normalized = re.sub(r'[\s()+-]', '', str(value or ''))
    if re.fullmatch(r'0?[6-9][0-9]{9}', normalized):
        # Indian mobile typed without the country code.
        normalized = '91' + normalized[-10:]
    if not re.fullmatch(r'[1-9][0-9]{7,14}', normalized):
        raise ValueError('Enter a valid mobile number, for example 98765 43210 or +91 98765 43210.')
    return normalized


def booking_consent():
    """Gamers who book through Hash agree to booking updates in Hash's booking terms."""
    return (settings().get('BOOKING_CONSENT') or 'true').lower() == 'true'


def service_allowed(vendor_id, recipient, actor):
    """Explicit cafe record wins; otherwise Hash booking terms cover automated booking updates."""
    row = db.session.execute(text('SELECT service_consent FROM whatsapp_contacts WHERE vendor_id=:v AND recipient=:p'),
                             {'v': vendor_id, 'p': recipient}).first()
    if row is not None:
        return bool(row[0])
    return actor == 'automation' and booking_consent()


def demo_blocked(vendor_id, recipient):
    """Public demo cafes hold sample gamers, so they may only message Hash's own test numbers.

    DEMO_WHATSAPP_TEST_NUMBERS is a comma-separated list, for example "98765 43210,+91 98765 43211".
    """
    from utils.demo_mode import side_effects_blocked
    if not side_effects_blocked(vendor_id):
        return False
    allowed = set()
    for number in os.getenv('DEMO_WHATSAPP_TEST_NUMBERS', '').split(','):
        try:
            allowed.add(phone(number))
        except ValueError:
            continue
    return recipient not in allowed


def valid_signature(raw, signature):
    secret = settings()['APP_SECRET']
    expected = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(expected, signature or '')


def process_one(message_id=None):
    if not configured():
        return False
    query="""SELECT * FROM whatsapp_outbox
        WHERE status='queued' AND next_attempt<=now()"""
    params={}
    if message_id is not None:
        query+=" AND id=:message_id"
        params['message_id']=message_id
    query+=" ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1"
    row = db.session.execute(text(query),params).mappings().first()
    if not row:
        db.session.rollback()
        return False
    row = dict(row)
    opted_out = db.session.execute(text('SELECT 1 FROM whatsapp_optouts WHERE recipient=:recipient'),row).first()
    from services.whatsapp_automation import preferences
    from datetime import datetime, timezone
    policy = preferences(row['vendor_id'])
    suppressed = not policy.get(row['purpose'], False)
    if row.get('expires_at') and row['expires_at'] <= datetime.now(timezone.utc):
        suppressed = True
    reason = None
    if demo_blocked(row['vendor_id'], row['recipient']):
        suppressed, reason = True, 'This is a demo cafe, so WhatsApp messages are not sent.'
    if row['purpose'] == 'promotions':
        consent = db.session.execute(text('SELECT 1 FROM whatsapp_contacts WHERE vendor_id=:v AND recipient=:p AND marketing_consent=true'), {'v':row['vendor_id'],'p':row['recipient']}).first()
        suppressed = suppressed or not consent
    elif row['purpose'] in ('confirmations','reminders','cancellations','invoices','memberships','credit_dues'):
        suppressed = suppressed or not service_allowed(row['vendor_id'], row['recipient'], row['actor'])
    if opted_out or suppressed:
        db.session.execute(text("UPDATE whatsapp_outbox SET status='suppressed',error=:reason,updated_at=now() WHERE id=:id"),dict(id=row['id'],reason=reason))
        from services.whatsapp_billing import refund_message
        refund_message(row['id'])
        db.session.commit()
        return True
    db.session.execute(text("UPDATE whatsapp_outbox SET status='sending',attempts=attempts+1,updated_at=now() WHERE id=:id"),row)
    db.session.commit()
    c = settings()
    payload = {'messaging_product':'whatsapp','to':row['recipient'],'type':'template',
        'biz_opaque_callback_data':str(row['id']),
        'template':{'name':row['template'],'language':{'code':row['language']}}}
    if row['parameters']:
        from services.whatsapp_catalog import components
        payload['template']['components'] = components(row['template'], row['parameters'])
    status, provider, error = 'unknown', None, 'Delivery outcome unknown; inspect Meta before resending.'
    try:
        response = requests.post(f"https://graph.facebook.com/{c['API_VERSION']}/{c['PHONE_NUMBER_ID']}/messages",
            headers={'Authorization':f"Bearer {c['ACCESS_TOKEN']}"},json=payload,timeout=20)
        if response.ok:
            provider = response.json()['messages'][0]['id']
            status, error = 'sent', None
        elif response.status_code == 429 and row['attempts'] < 4:
            status, error = 'queued', 'Meta rate limit; queued for retry.'
        else:
            try:
                provider_error=response.json().get('error',{}).get('message')
            except (ValueError,AttributeError):
                provider_error=None
            if provider_error:
                provider_error=str(provider_error)
                for secret in (c.get('ACCESS_TOKEN'),c.get('APP_SECRET'),c.get('VERIFY_TOKEN')):
                    if secret:provider_error=provider_error.replace(secret,'[redacted]')
            status, error = 'failed', f'Meta rejected message (HTTP {response.status_code})'+(f': {provider_error[:400]}' if provider_error else '. Check template and sender configuration.')
    except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
        # A timeout can mean Meta accepted it. Never automatically duplicate a message.
        if isinstance(exc,requests.RequestException):
            error=f'Meta request failed: {type(exc).__name__}. Delivery outcome is unknown; inspect Meta before resending.'
    updated = db.session.execute(text("""UPDATE whatsapp_outbox SET status=:status,provider_id=COALESCE(provider_id,:provider),
        error=:error,updated_at=now(),next_attempt=now()+interval '5 minutes'
        WHERE id=:id AND status='sending'"""),dict(id=row['id'],status=status,provider=provider,error=error))
    if status == 'failed' and updated.rowcount:
        from services.whatsapp_billing import refund_message
        refund_message(row['id'])
    db.session.commit()
    return True
