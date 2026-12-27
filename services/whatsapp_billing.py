"""Prepaid credits: all grants verified server-side and ledger entries idempotent."""
import os
import json
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import text
from db.extensions import db

SECRET_FIELDS={'ACCESS_TOKEN','APP_SECRET','VERIFY_TOKEN','PAYMENT_WEBHOOK_SECRET'}
CONFIG_FIELDS=SECRET_FIELDS|{'ENABLED','PHONE_NUMBER_ID','API_VERSION','TEMPLATES','PACK_PRICE_PAISE','PACK_SIZE','WABA_ID','CATALOG','BOOKING_CONSENT','DISPLAY_PHONE'}
DEFAULT_PACK_SIZE=100
MAX_PACK_SIZE=100000
MAX_ADMIN_GRANT=10000
# Starts with 'purchase:' so the cafe dashboard lists it as "Messages added".
ADMIN_GRANT='purchase:admin:'


def _config_cipher():
    key=os.getenv('WHATSAPP_CONFIG_KEY')
    if not key:raise ValueError('Set WHATSAPP_CONFIG_KEY on the booking server before saving credentials.')
    try:return Fernet(key.encode())
    except (TypeError,ValueError) as error:
        raise ValueError('WHATSAPP_CONFIG_KEY is not a valid Fernet key. Set the complete generated key on the booking server without quotes or spaces.') from error


def read_config():
    row=db.session.execute(text('SELECT values_encrypted FROM whatsapp_config WHERE id=1')).first()
    if not row:return {}
    cipher=_config_cipher()
    try:
        return json.loads(cipher.decrypt(row[0].encode()))
    except InvalidToken as error:
        raise ValueError('Saved WhatsApp settings cannot be decrypted. Restore the original WHATSAPP_CONFIG_KEY on the booking server.') from error
    except (TypeError,ValueError) as error:
        raise ValueError('WHATSAPP_CONFIG_KEY on the booking server is invalid. Use the original Fernet key.') from error


def save_config(values):
    cipher=_config_cipher()
    unknown=set(values)-CONFIG_FIELDS
    if unknown:raise ValueError('Unknown configuration field')
    merged=read_config()
    for key,value in values.items():
        if key in SECRET_FIELDS and not value:continue
        merged[key]=str(value)
    price=merged.get('PACK_PRICE_PAISE','0')
    if not price.isdigit() or not 100<=int(price)<=10000000:raise ValueError('Pack price must be between ₹1 and ₹100,000.')
    size=merged.get('PACK_SIZE') or str(DEFAULT_PACK_SIZE)
    if not size.isdigit() or not 1<=int(size)<=MAX_PACK_SIZE:raise ValueError('Messages in a pack must be a whole number from 1 to 100,000.')
    if int(size)!=DEFAULT_PACK_SIZE and not pack_size_ready():raise ValueError('Run sql/20261226_whatsapp_pack_size.sql on the booking database before changing the number of messages.')
    import re
    if merged.get('PHONE_NUMBER_ID') and not re.fullmatch(r'\d+',merged['PHONE_NUMBER_ID']):raise ValueError('Phone number ID must be numeric.')
    if merged.get('API_VERSION') and not re.fullmatch(r'v\d+\.0',merged['API_VERSION']):raise ValueError('Use a Meta Graph API release version ending in .0, for example v27.0.')
    if merged.get('WABA_ID') and not merged['WABA_ID'].isdigit():raise ValueError('WABA ID must be numeric.')
    if merged.get('API_VERSION') and int(merged['API_VERSION'].split('.')[0][1:])<20:raise ValueError('Choose a currently supported Meta API version, not v1.0.')
    rows=json.loads(merged.get('TEMPLATES') or '[]')
    if not isinstance(rows,list) or len(rows)>30:raise ValueError('Provide up to 30 templates.')
    for row in rows:
        if not isinstance(row,dict) or not re.fullmatch(r'[a-z0-9_]+',str(row.get('name',''))) or not re.fullmatch(r'[A-Za-z_]+',str(row.get('language',''))) or not isinstance(row.get('fields'),list) or len(row['fields'])>20 or any(not isinstance(f,str) or not f.strip() or len(f)>100 for f in row['fields']):raise ValueError('Invalid template name, language or field labels.')
    if merged.get('ENABLED','false').lower() not in ('true','false'):raise ValueError('Choose enabled or disabled.')
    if merged.get('BOOKING_CONSENT','true').lower() not in ('true','false'):raise ValueError('Choose whether Hash booking terms cover booking updates.')
    if merged.get('DISPLAY_PHONE') and not re.fullmatch(r'\+?[1-9][0-9]{7,14}',merged['DISPLAY_PHONE'].replace(' ','')):raise ValueError('Enter the WhatsApp number with country code, for example +91 98765 43210.')
    from services.whatsapp_catalog import validate_override
    try:catalog=json.loads(merged.get('CATALOG') or '{}')
    except ValueError:raise ValueError('Message catalog overrides must be valid JSON.')
    if not isinstance(catalog,dict):raise ValueError('Message catalog overrides must be an object.')
    for kind,row in catalog.items():validate_override(kind,row)
    warning=None
    # Templates are managed by Hash's catalog, so only the sender credentials gate sending.
    if merged.get('ENABLED','false').lower()=='true' and not all(merged.get(k) for k in ('ACCESS_TOKEN','APP_SECRET','VERIFY_TOKEN','PHONE_NUMBER_ID','API_VERSION')):
        merged['ENABLED']='false'
        warning='Settings saved. Sending stays off until the sender credentials are complete.'
    encrypted=cipher.encrypt(json.dumps(merged).encode()).decode()
    db.session.execute(text("INSERT INTO whatsapp_config(id,values_encrypted) VALUES(1,:v) ON CONFLICT(id) DO UPDATE SET values_encrypted=:v,updated_at=now()"),{'v':encrypted})
    db.session.commit()
    return warning


def pack_size(values):
    return int(values.get('PACK_SIZE') or DEFAULT_PACK_SIZE)


def pack_size_ready():
    """The first version of the purchases table only accepted packs of 100 messages."""
    rule=db.session.execute(text("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid=to_regclass('whatsapp_purchases') AND conname='whatsapp_purchases_credits_check'""")).scalar()
    return not rule or '= 100' not in rule


def credit(vendor_id,delta,reference):
    db.session.execute(text('INSERT INTO whatsapp_wallet(vendor_id) VALUES(:v) ON CONFLICT DO NOTHING'),{'v':vendor_id})
    balance=db.session.execute(text('SELECT credits FROM whatsapp_wallet WHERE vendor_id=:v FOR UPDATE'),{'v':vendor_id}).scalar()
    if db.session.execute(text('SELECT 1 FROM whatsapp_credit_ledger WHERE reference=:r'),{'r':reference}).first():return True
    if balance+delta<0:return False
    db.session.execute(text('INSERT INTO whatsapp_credit_ledger(vendor_id,delta,reference) VALUES(:v,:d,:r)'),{'v':vendor_id,'d':delta,'r':reference})
    db.session.execute(text('UPDATE whatsapp_wallet SET credits=credits+:d WHERE vendor_id=:v'),{'v':vendor_id,'d':delta})
    return True


def refund_message(message_id):
    row=db.session.execute(text('SELECT vendor_id FROM whatsapp_outbox WHERE id=:id'),{'id':message_id}).first()
    if row and db.session.execute(text('SELECT 1 FROM whatsapp_credit_ledger WHERE reference=:r'),{'r':'send:'+str(message_id)}).first():
        credit(row[0],1,'refund:'+str(message_id))


def grant_from_admin(vendor_id,credits,key):
    """Add messages given by Hash. Returns what this key added, also when the request is repeated."""
    from services.whatsapp_automation import ensure_settings
    reference=f'{ADMIN_GRANT}{vendor_id}:{key}'
    credit(vendor_id,credits,reference)
    ensure_settings(vendor_id)
    added=db.session.execute(text('SELECT delta FROM whatsapp_credit_ledger WHERE reference=:r'),{'r':reference}).scalar()
    db.session.commit()
    return added


def grant_purchase(client,order_id,payment_id,vendor_id=None):
    purchase=db.session.execute(text('SELECT * FROM whatsapp_purchases WHERE order_id=:o FOR UPDATE'),{'o':order_id}).mappings().first()
    if not purchase or (vendor_id is not None and purchase['vendor_id']!=vendor_id):raise ValueError('Purchase not found for this cafe.')
    if purchase['status']=='paid':
        db.session.commit()
        return 0
    payment=client.payment.fetch(payment_id)
    if payment.get('status')!='captured' or payment.get('order_id')!=order_id or payment.get('currency')!='INR' or payment.get('amount')!=purchase['amount_paise']:
        raise ValueError('Payment is not captured or does not match this pack.')
    credit(purchase['vendor_id'],purchase['credits'],'purchase:'+str(purchase['id']))
    # First pack switches on the default booking updates for this cafe.
    db.session.execute(text('''INSERT INTO whatsapp_cafe_settings(vendor_id) VALUES(:v) ON CONFLICT(vendor_id) DO NOTHING'''),{'v':purchase['vendor_id']})
    db.session.execute(text("UPDATE whatsapp_purchases SET status='paid',payment_id=:p,paid_at=now() WHERE id=:id"),{'p':payment_id,'id':purchase['id']})
    db.session.commit()
    return purchase['credits']
