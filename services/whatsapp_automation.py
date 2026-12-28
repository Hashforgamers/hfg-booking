"""Cafe automations on HFG's shared sender and prepaid outbox.

Cafes only switch messages on or off. Templates come from the Hash-managed catalog
(services.whatsapp_catalog); a template a cafe picked under the old settings keeps working.
"""
import uuid
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import text
from db.extensions import db
from services.whatsapp import templates, phone, configured, service_allowed, demo_blocked
from services.whatsapp_billing import credit
from services import whatsapp_catalog as catalog

# Booking updates are on by default: every cafe gets confirmations, reminders and booking-link
# replies as soon as it has message credits, without any setup.
DEFAULTS={'confirmations':True,'reminders':True,'updates':True,'promotions':False,'booking_link':True,
          # Newer messages start off, so a cafe only spends credits on them after choosing to.
          'cancellations':False,'invoices':False,'memberships':False,'credit_dues':False,
          # Where the WhatsApp switch starts on a new desk booking. Staff can still change it per booking.
          'desk_confirmation_default':True,
          'reminder_minutes':60,'confirmation_template':'','reminder_template':'','booking_template':'','booking_url':''}
TOKENS={'customer','cafe','booking_id','date','time','date and time','booking_url'}
# A walk-in often starts the minute it is booked, so its confirmation may go out this long after booking.
WALK_IN_WINDOW=timedelta(minutes=15)
KIND_FOR={'booking':'booking_link'}
# Bookings gamers make themselves; everything else was made by the cafe's staff or kiosk.
ONLINE_CHANNELS={'app','web','website','booking_link'}
# A longer visit is saved as one booking per slot. This drops every part except the first, so a gamer
# gets one message per visit.
FIRST_PART='''NOT EXISTS (SELECT 1 FROM bookings p JOIN transactions pt ON pt.booking_id=p.id LEFT JOIN slots ps ON ps.id=p.slot_id
                WHERE p.user_id=b.user_id AND p.game_id=b.game_id AND p.id<>b.id AND pt.booked_date=t.booked_date
                  AND p.created_at BETWEEN b.created_at-interval '1 minute' AND b.created_at+interval '1 minute'
                  AND COALESCE(p.custom_end_time,ps.end_time)=COALESCE(b.custom_start_time,s.start_time)
                  AND CASE WHEN b.status='cancelled' THEN p.status='cancelled' ELSE p.status IN ('confirmed','checked_in','completed') END)'''


def preferences(vendor):
    row=db.session.execute(text('SELECT preferences FROM whatsapp_cafe_settings WHERE vendor_id=:v'),{'v':vendor}).first()
    return {**DEFAULTS,**(row[0] if row else {})}


def ensure_settings(vendor):
    """Start a cafe on the defaults. enabled_since keeps older bookings from being confirmed."""
    db.session.execute(text('''INSERT INTO whatsapp_cafe_settings(vendor_id,preferences) VALUES(:v,CAST(:p AS jsonb))
        ON CONFLICT(vendor_id) DO NOTHING'''),{'v':vendor,'p':json.dumps(DEFAULTS)})


# The name gamers see: the display name from the cafe's settings, or its registered name when that is blank.
CAFE_NAME="COALESCE(NULLIF(trim(v.display_name),''),v.cafe_name)"


def cafe_public_name(vendor):
    return db.session.execute(text(f'SELECT {CAFE_NAME} FROM vendors v WHERE v.id=:v'),{'v':vendor}).scalar()


def cafe_booking_url(vendor,prefs=None,cafe_name=None):
    prefs=prefs or preferences(vendor)
    if cafe_name is None:
        cafe_name=cafe_public_name(vendor)
    return catalog.booking_url(vendor,cafe_name,prefs.get('booking_url'))


def enqueue(vendor,recipient,template,values,key,note,purpose="updates",expires_at=None):
    if demo_blocked(vendor,recipient):return  # public demo cafes only message Hash's own test numbers
    mid=str(uuid.uuid5(uuid.NAMESPACE_URL,'hfg-whatsapp:'+key))
    db.session.execute(text('SELECT id FROM vendors WHERE id=:v FOR UPDATE'),{'v':vendor})
    if db.session.execute(text('SELECT 1 FROM whatsapp_outbox WHERE id=:id'),{'id':mid}).first():return
    if db.session.execute(text('SELECT 1 FROM whatsapp_optouts WHERE recipient=:p'),{'p':recipient}).first():return
    if db.session.execute(text('SELECT 1 FROM whatsapp_undeliverable WHERE recipient=:p'),{'p':recipient}).first():return
    if not credit(vendor,-1,'send:'+mid):return
    db.session.execute(text('''INSERT INTO whatsapp_outbox(id,vendor_id,recipient,template,language,parameters,consent_note,actor,purpose,expires_at)
        VALUES(:id,:v,:p,:t,:l,CAST(:params AS jsonb),:note,'automation',:purpose,:expires_at)'''),
        dict(id=mid,v=vendor,p=recipient,t=template['name'],l=template['language'],params=json.dumps(values),note=note,purpose=purpose,expires_at=expires_at))


def selected_template(key):
    return next((t for t in templates() if t['name']+':'+t['language']==key),None)


def template_for(kind,prefs,status_rows=None,legacy=None):
    """The cafe's legacy choice if it still exists, otherwise Hash's catalog template once approved."""
    legacy=templates() if legacy is None else legacy
    chosen=prefs.get(kind+'_template') or ''
    if chosen:
        t=next((t for t in legacy if t['name']+':'+t['language']==chosen),None)
        if t:return t
    catalog_kind=KIND_FOR.get(kind,kind)
    if not catalog.ready(catalog_kind,status_rows,legacy):return None
    item=catalog.entry(catalog_kind,status_rows)
    return {'name':item['template'],'language':item['language'],'fields':item['fields']}


def automate_bookings():
    if not configured():return
    # Cafes with settings, plus any cafe holding credits: they bought messages, so updates are on.
    policies=db.session.execute(text('''SELECT v.vendor_id,s.enabled_since FROM (
            SELECT vendor_id FROM whatsapp_cafe_settings UNION SELECT vendor_id FROM whatsapp_wallet WHERE credits>0) v
        LEFT JOIN whatsapp_cafe_settings s ON s.vendor_id=v.vendor_id''')).mappings().all()
    status_rows=catalog.statuses();legacy=templates()
    now=datetime.now(ZoneInfo('Asia/Kolkata')).replace(tzinfo=None)
    for policy in policies:
        vendor=policy['vendor_id']
        if policy['enabled_since'] is None:
            ensure_settings(vendor);db.session.commit()
            continue
        prefs=preferences(vendor)
        if not (prefs['confirmations'] or prefs['reminders']):continue
        # Persisted confirmed bookings only; pending payments never trigger confirmations.
        rows=db.session.execute(text(f'''SELECT DISTINCT ON (b.id) b.id,b.created_at,u.name,ci.phone,{CAFE_NAME} AS cafe_name,a.game_name,
            t.booked_date,COALESCE(b.custom_start_time,s.start_time) AS start_time,b.status,t.source_channel,
            b.created_at>now()-make_interval(mins=>:window) AS just_booked
            FROM bookings b JOIN available_games a ON a.id=b.game_id JOIN vendors v ON v.id=a.vendor_id
            JOIN users u ON u.id=b.user_id JOIN contact_info ci ON ci.parent_id=u.id AND ci.parent_type='user'
            JOIN transactions t ON t.booking_id=b.id AND t.vendor_id=a.vendor_id
            LEFT JOIN slots s ON s.id=b.slot_id
            WHERE a.vendor_id=:v AND (b.status='confirmed'
                -- Walk-ins that start right away are already in session; kiosk continuations are not new bookings.
                OR (b.status='checked_in' AND b.created_at>now()-make_interval(mins=>:window)
                    AND b.squad_details->>'continuation_of_booking_id' IS NULL))
              AND COALESCE(b.squad_details->>'whatsapp_off','')<>'true'
              AND {FIRST_PART}
              AND t.booked_date BETWEEN (now() AT TIME ZONE 'Asia/Kolkata')::date AND (now() AT TIME ZONE 'Asia/Kolkata')::date+3
            ORDER BY b.id,t.id DESC LIMIT 1000'''),{'v':vendor,'window':int(WALK_IN_WINDOW.total_seconds()//60)}).mappings().all()
        for row in rows:
            try:recipient=phone(row['phone'])
            except ValueError:continue
            if not row['start_time'] or not service_allowed(vendor,recipient,'automation'):continue
            contact=db.session.execute(text('SELECT consent_note FROM whatsapp_contacts WHERE vendor_id=:v AND recipient=:p AND service_consent=true'),{'v':vendor,'p':recipient}).first()
            note=contact[0] if contact else 'Booked through Hash; booking updates are covered by the Hash booking terms.'
            start=datetime.combine(row['booked_date'],row['start_time'])
            first_name=(row['name'] or '').strip().split(' ')[0] or 'Gamer'
            day=catalog.format_date(row['booked_date']);clock=catalog.format_time(row['start_time'])
            tokens={'customer':first_name,'cafe':row['cafe_name'],'booking_id':str(row['id']),
                'date':day,'time':clock,'date and time':f'{day}, {clock}',
                'setup':row['game_name'] or 'Gaming setup','booking_path':catalog.booking_path(vendor,row['cafe_name']),
                'booking_url':cafe_booking_url(vendor,prefs,row['cafe_name'])}
            starts_at=start.replace(tzinfo=ZoneInfo('Asia/Kolkata'))
            for kind in ('confirmation','reminder'):
                if kind=='confirmation' and not (prefs['confirmations'] and row['created_at']>=policy['enabled_since'] and (start>now or row['just_booked'])):continue
                if kind=='reminder' and row['status']!='confirmed':continue
                if kind=='reminder' and not (prefs['reminders'] and 0<(start-now).total_seconds()<=prefs['reminder_minutes']*60):continue
                online=kind=='confirmation' and str(row['source_channel'] or '').lower() in ONLINE_CHANNELS
                template=(template_for('confirmation',prefs,status_rows,legacy) if online and prefs['confirmation_template'] else None) \
                    or template_for('app_confirmation' if online else kind,prefs,status_rows,legacy)
                if not template:continue
                values=[str(tokens.get(field.lower(),'')) for field in template['fields']]
                if any(not v for v in values):continue
                enqueue(vendor,recipient,template,values,f'{kind}:{vendor}:{row["id"]}',note,purpose='confirmations' if kind=='confirmation' else 'reminders',expires_at=max(starts_at,row['created_at']+WALK_IN_WINDOW) if kind=='confirmation' else starts_at)
                db.session.commit()


def booking_enquiry(item):
    """Explicit cafe keyword avoids guessing recipients across the shared HFG number."""
    import re
    match=re.fullmatch(r'BOOK\s*#?\s*(\d+)',str(item.get('text',{}).get('body','')).strip(),re.I)
    if not match:return
    vendor=int(match.group(1))
    cafe=cafe_public_name(vendor)
    if not cafe:return
    prefs=preferences(vendor)
    if not prefs['booking_link']:return
    template=template_for('booking',prefs)
    if not template:return
    recipient=phone(item.get('from'))
    if db.session.execute(text("SELECT 1 FROM whatsapp_outbox WHERE vendor_id=:v AND recipient=:p AND purpose='booking_link' AND created_at>now()-interval '1 hour'"),{'v':vendor,'p':recipient}).first():return
    tokens={'booking_url':cafe_booking_url(vendor,prefs,cafe),'cafe':cafe,'booking_path':catalog.booking_path(vendor,cafe)}
    values=[tokens.get(field.lower(),'') for field in template['fields']]
    if any(not v for v in values):return
    enqueue(vendor,recipient,template,values,'inbound:'+str(item.get('id')),'Customer requested a booking link with BOOK keyword.',purpose='booking_link')
