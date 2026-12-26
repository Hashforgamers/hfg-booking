import re
import uuid
import json
import hmac
from flask import Blueprint, request, jsonify, g
from sqlalchemy import text
from db.extensions import db
from services.vendor_access import require_vendor_permission
from services.whatsapp_billing import credit, refund_message, pack_size
from services.whatsapp import settings, configured, templates, phone, valid_signature, process_one
from services import whatsapp_catalog as catalog

whatsapp = Blueprint('whatsapp', __name__)


LABELS={'confirmations':'Booking confirmation','reminders':'Session reminder','booking_link':'Booking link','updates':'Customer update','promotions':'Offer',
        'cancellations':'Booking cancelled','invoices':'Session bill','memberships':'Membership','credit_dues':'Credit reminder'}


@whatsapp.get('/vendor/<int:vendor_id>/whatsapp')
@require_vendor_permission('account.manage')
def whatsapp_status(vendor_id):
    from services.whatsapp_automation import preferences,cafe_booking_url
    from services import whatsapp_catalog as catalog
    rows = db.session.execute(text("""SELECT id,recipient,template,purpose,status,error,actor,created_at
        FROM whatsapp_outbox WHERE vendor_id=:v ORDER BY created_at DESC LIMIT 50"""),{'v':vendor_id}).mappings()
    balance=db.session.execute(text('SELECT credits FROM whatsapp_wallet WHERE vendor_id=:v'),{'v':vendor_id}).scalar() or 0
    ledger=db.session.execute(text('SELECT delta,reference,created_at FROM whatsapp_credit_ledger WHERE vendor_id=:v ORDER BY id DESC LIMIT 30'),{'v':vendor_id}).mappings().all()
    stats=db.session.execute(text("""SELECT count(*) FILTER(WHERE status IN ('sent','delivered','read')) AS sent,
        count(*) FILTER(WHERE status IN ('delivered','read')) AS delivered,count(*) FILTER(WHERE status='read') AS read
        FROM whatsapp_outbox WHERE vendor_id=:v AND created_at>=date_trunc('month',now() AT TIME ZONE 'Asia/Kolkata') AT TIME ZONE 'Asia/Kolkata'"""),{'v':vendor_id}).mappings().one()
    cafe=db.session.execute(text('SELECT cafe_name FROM vendors WHERE id=:v'),{'v':vendor_id}).scalar() or ''
    prefs=preferences(vendor_id);url=cafe_booking_url(vendor_id,prefs,cafe)
    status_rows=catalog.statuses();legacy=templates();live=bool(configured())
    c=settings();sender_phone=''.join(ch for ch in str(c.get('DISPLAY_PHONE') or '') if ch.isdigit())
    catalog_rows=[dict(kind=k,purpose=catalog.CATALOG[k]['purpose'],title=catalog.CATALOG[k]['title'],
        description=catalog.CATALOG[k]['description'],ready=catalog.ready(k,status_rows,legacy),
        preview=catalog.preview(k,cafe or None,url,status_rows=status_rows),button=catalog.entry(k,status_rows).get('button')) for k in catalog.KINDS]
    response = jsonify(ledger=[dict(r) for r in ledger],credits=balance,pack_price_paise=int(c.get('PACK_PRICE_PAISE') or 0),pack_size=pack_size(c),
        sender='Hash for Gamers',sender_phone=sender_phone,configured=live,templates=legacy,
        cafe_name=cafe,preferences=prefs,booking_url=url,booking_code=f'BOOK {vendor_id}',catalog=catalog_rows,stats=dict(stats),
        messages=[dict(id=str(r['id']),recipient='••••'+r['recipient'][-4:],template=r['template'],purpose=r['purpose'],
            label=LABELS.get(r['purpose'],r['template']),automatic=r['actor']=='automation',status=r['status'],error=r['error'],
            created_at=r['created_at'].isoformat()) for r in rows])
    response.headers['Cache-Control']='no-store'
    return response


@whatsapp.get('/vendor/<int:vendor_id>/whatsapp/low-messages')
@require_vendor_permission('account.manage')
def low_messages(vendor_id):
    """The bell alert for people who can top up, or null."""
    from services.whatsapp_low_credit import low_message_alert
    response=jsonify(alert=low_message_alert(vendor_id))
    response.headers['Cache-Control']='no-store'
    return response


def catalog_message(vendor_id,body):
    """Simple send: the cafe picks update or offer and types a note; Hash fills the template."""
    from services import whatsapp_catalog as catalog
    from services.whatsapp_automation import cafe_booking_url
    kind=body.get('kind')
    if kind not in ('update','promotion'):raise ValueError('Choose an update or an offer.')
    if not catalog.ready(kind):raise LookupError('Hash is finishing WhatsApp setup for this message type. Please try again shortly.')
    item=catalog.entry(kind)
    note=catalog.clean_text(body.get('message'),300)
    if len(note)<3:raise ValueError('Write a short message for the customer.')
    cafe=db.session.execute(text('SELECT cafe_name FROM vendors WHERE id=:v'),{'v':vendor_id}).scalar() or 'your cafe'
    name=catalog.clean_text(body.get('customer_name') or '',60).split(' ')[0] or 'Gamer'
    tokens={'customer':name,'cafe':cafe,'message':note,'booking_url':cafe_booking_url(vendor_id,None,cafe),
            'booking_path':catalog.booking_path(vendor_id,cafe)}
    values=[tokens.get(f,'') for f in item['fields']]
    if any(not v for v in values):raise ValueError('This message type is not available right now.')
    return {'name':item['template'],'language':item['language'],'fields':item['fields']},values,item['purpose']


@whatsapp.post('/vendor/<int:vendor_id>/whatsapp/messages')
@require_vendor_permission('account.manage')
def queue_whatsapp(vendor_id):
    if not configured():
        return jsonify(error='WhatsApp is being set up by Hash. You will be able to send messages shortly.'),503
    body=request.get_json(silent=True) or {}
    from services.whatsapp_automation import preferences
    prefs=preferences(vendor_id)
    simple='kind' in body
    try:
        if simple:
            template,values,purpose=catalog_message(vendor_id,body)
        else:
            purpose=body.get('purpose','updates')
            template=next((t for t in templates() if t['name']==body.get('template') and t['language']==body.get('language')),None)
            values=body.get('parameters')
            if not template or not isinstance(values,list) or len(values)!=len(template['fields']) or any(not isinstance(v,str) or not v.strip() or len(v)>500 for v in values):
                raise ValueError('Choose a configured template and fill every field (maximum 500 characters).')
        if purpose not in ('updates','promotions') or not prefs[purpose]:
            raise PermissionError('Turn on '+('offers' if purpose=='promotions' else 'customer updates')+' in WhatsApp settings first.')
        message_id=str(uuid.UUID(str(body.get('idempotency_key'))))
        recipient=phone(body.get('recipient'))
        note=body.get('consent_note')
        if body.get('consent') is not True or not isinstance(note,str) or not 3<=len(note.strip())<=500:
            raise ValueError('Confirm that this customer agreed to receive messages from you.')
    except (LookupError,PermissionError) as error:
        return jsonify(error=str(error)),409
    except (ValueError,TypeError,AttributeError) as error:
        return jsonify(error=str(error)),400
    if purpose=='promotions' and simple:
        # Ticking "agreed to offers" in the send form records that consent for next time.
        db.session.execute(text('''INSERT INTO whatsapp_contacts(vendor_id,recipient,service_consent,marketing_consent,consent_note)
            VALUES(:v,:p,true,true,:n) ON CONFLICT(vendor_id,recipient) DO UPDATE SET marketing_consent=true,consent_note=:n,updated_at=now()'''),
            {'v':vendor_id,'p':recipient,'n':note.strip()})
    if purpose=='promotions':
        allowed=db.session.execute(text('SELECT 1 FROM whatsapp_contacts WHERE vendor_id=:v AND recipient=:p AND marketing_consent=true'),{'v':vendor_id,'p':recipient}).first()
        if not allowed:return jsonify(error='This customer has not agreed to receive offers yet. Mark them as opted in to offers first.'),409
    existing=db.session.execute(text('SELECT vendor_id,recipient,template,language,parameters,status FROM whatsapp_outbox WHERE id=:id'),{'id':message_id}).first()
    if existing:
        if existing[0]!=vendor_id:return jsonify(error='Message key is already in use.'),409
        if (existing[1],existing[2],existing[3],existing[4])!=(recipient,template['name'],template['language'],values):
            return jsonify(error='Message key was used for different content. Refresh before sending.'),409
        if existing[5]=='queued':process_one(message_id)
        current=db.session.execute(text('SELECT status,error FROM whatsapp_outbox WHERE id=:id'),{'id':message_id}).first()
        return jsonify(id=message_id,queued=True,status=current[0],error=current[1]),200
    if db.session.execute(text('SELECT 1 FROM whatsapp_optouts WHERE recipient=:p'),{'p':recipient}).first():
        return jsonify(error='This customer replied STOP, so we can’t message them on WhatsApp.'),409
    if db.session.execute(text('SELECT 1 FROM whatsapp_undeliverable WHERE recipient=:p'),{'p':recipient}).first():
        return jsonify(error='This number is not on WhatsApp, so we did not spend a credit on it.'),409
    # Serialize per-cafe limits even when multiple dashboard requests arrive together.
    db.session.execute(text('SELECT id FROM vendors WHERE id=:v FOR UPDATE'),{'v':vendor_id})
    count=db.session.execute(text("SELECT count(*) FROM whatsapp_outbox WHERE vendor_id=:v AND created_at>now()-interval '1 hour'"),{'v':vendor_id}).scalar()
    if count>=100:return jsonify(error='Hourly message limit reached. Please try later.'),429
    if not credit(vendor_id,-1,'send:'+message_id):
        db.session.rollback()
        return jsonify(error='You’re out of message credits. Top up to keep sending.'),402
    db.session.execute(text("""INSERT INTO whatsapp_outbox(id,vendor_id,recipient,template,language,parameters,consent_note,actor,purpose)
        VALUES(:id,:v,:p,:t,:l,CAST(:params AS jsonb),:note,:actor,:purpose) ON CONFLICT(id) DO NOTHING"""),
        dict(id=message_id,v=vendor_id,p=recipient,t=template['name'],l=template['language'],params=json.dumps(values),note=note.strip(),
             purpose=purpose,actor=str((g.vendor_claims.get('staff') or {}).get('id') or 'owner')))
    db.session.commit()
    # Dispatch this interactive send immediately so delivery failures are visible to staff
    # without waiting for the periodic worker. The durable outbox remains the source of truth.
    process_one(message_id)
    current=db.session.execute(text('SELECT status,error FROM whatsapp_outbox WHERE id=:id'),{'id':message_id}).first()
    return jsonify(id=message_id,queued=True,status=current[0],error=current[1]),202


# A reply counts only when it is the whole message, so "don't stop" or "start time?" changes nothing.
STOP_WORDS={'stop','stop all','stop please','please stop','stop messages','stop offers','stop promotions','unsubscribe'}
START_WORDS={'start','unstop','subscribe'}


# Meta reports why a message failed only in the delivery callback, as a numeric code.
# Cafes read these texts, so the ones only Hash can fix say so. Every failed message is refunded.
FAILURE_REASONS={
    '131042':'Hash is finishing WhatsApp billing with Meta.',
    '131031':'Meta has paused the Hash WhatsApp account. Hash needs to fix this.',
    '131048':'Meta is limiting the Hash number for now. Try again later.',
    '131026':'This number cannot receive WhatsApp messages.',
    '131021':'This is the number Hash sends from, so it cannot receive messages.',
    '131049':'Meta limits how many offers a gamer gets. Wait at least 24 hours.',
    '131050':'This gamer stopped offers on WhatsApp.',
}


def failure_reason(item):
    codes=[str(e.get('code')) for e in item.get('errors') or [] if isinstance(e,dict) and str(e.get('code')).isdigit()]
    if not codes:return 'WhatsApp delivery failed.'
    return f"{FAILURE_REASONS.get(codes[0],'WhatsApp delivery failed.')} (Meta code {codes[0]})"


@whatsapp.route('/whatsapp/webhook',methods=['GET','POST'])
def whatsapp_webhook():
    c=settings()
    if request.method=='GET':
        if c['VERIFY_TOKEN'] and request.args.get('hub.mode')=='subscribe' and hmac.compare_digest(request.args.get('hub.verify_token',''),c['VERIFY_TOKEN']):
            db.session.execute(text("INSERT INTO whatsapp_provider_checks(name) VALUES('meta_verification') ON CONFLICT(name) DO UPDATE SET observed_at=now()"))
            db.session.commit()
            return request.args.get('hub.challenge',''),200
        return '',403
    if not valid_signature(request.get_data(),request.headers.get('X-Hub-Signature-256')):
        return '',403
    body=request.get_json(silent=True) or {}
    for entry in body.get('entry',[]):
        for change in entry.get('changes',[]):
            value=change.get('value',{})
            if value.get('metadata',{}).get('phone_number_id')!=c['PHONE_NUMBER_ID']:continue
            db.session.execute(text("INSERT INTO whatsapp_provider_checks(name) VALUES('meta_signed_callback') ON CONFLICT(name) DO UPDATE SET observed_at=now()"))
            for item in value.get('statuses',[]):
                state=item.get('status')
                if state not in ('sent','delivered','read','failed'):continue
                db.session.execute(text("""UPDATE whatsapp_outbox SET status=:state,provider_id=COALESCE(provider_id,:pid),
                    error=:reason,updated_at=now()
                    WHERE (provider_id=:pid OR id::text=:callback)
                    AND status NOT IN ('read','suppressed','failed')
                    AND (status!='delivered' OR :state='read')"""),
                    dict(state=state,pid=item.get('id'),callback=item.get('biz_opaque_callback_data',''),
                         reason=failure_reason(item) if state=='failed' else None))
                if state=='failed' and any(str(e.get('code')) in ('131026','131021','131051') for e in item.get('errors',[]) if isinstance(e,dict)):
                    # Not a WhatsApp number (or cannot receive): skip it until a gamer proves it works, see below.
                    try:dead=phone(item.get('recipient_id'))
                    except ValueError:dead=None
                    if dead:db.session.execute(text('''INSERT INTO whatsapp_undeliverable(recipient,reason) VALUES(:p,:r)
                        ON CONFLICT(recipient) DO UPDATE SET reason=:r,created_at=now()'''),{'p':dead,'r':'Not reachable on WhatsApp'})
                if state in ('delivered','read'):
                    # Proof that the number works, for example after the gamer installed WhatsApp.
                    try:db.session.execute(text('DELETE FROM whatsapp_undeliverable WHERE recipient=:p'),{'p':phone(item.get('recipient_id'))})
                    except ValueError:pass
                if state=='failed':
                    failed=db.session.execute(text("SELECT id FROM whatsapp_outbox WHERE provider_id=:p AND status='failed'"),{'p':item.get('id')}).first()
                    if failed:refund_message(failed[0])
            for item in value.get('messages',[]):
                # Whoever writes to Hash is on WhatsApp, even if an earlier message could not be delivered.
                try:db.session.execute(text('DELETE FROM whatsapp_undeliverable WHERE recipient=:p'),{'p':phone(item.get('from'))})
                except ValueError:pass
                from services.whatsapp_automation import booking_enquiry
                booking_enquiry(item)
                word=' '.join(re.sub(r'[^a-z ]','',str(item.get('text',{}).get('body','')).lower()).split())
                if word in STOP_WORDS or word in START_WORDS:
                    try:recipient=phone(item.get('from'))
                    except ValueError:continue
                    if word in STOP_WORDS:db.session.execute(text('INSERT INTO whatsapp_optouts(recipient) VALUES(:p) ON CONFLICT DO NOTHING'),{'p':recipient})
                    else:db.session.execute(text('DELETE FROM whatsapp_optouts WHERE recipient=:p'),{'p':recipient})
    db.session.commit()
    return '',200


def register_whatsapp(app):
    app.register_blueprint(whatsapp,url_prefix='/api')
    @app.cli.command('whatsapp-dispatch')
    def dispatch():
        """Dispatch up to 100 queued messages. Schedule every minute."""
        from controllers.whatsapp_operations import refresh_catalog_statuses
        from services.whatsapp_automation import automate_bookings
        from services.whatsapp_events import automate_events
        from services.whatsapp_plan_messages import grant_plan_messages
        from services.whatsapp_low_credit import send_low_message_emails
        db.session.execute(text("UPDATE whatsapp_outbox SET status='unknown',error='Dispatch interrupted. Inspect Meta before resending.',updated_at=now() WHERE status='sending' AND updated_at<now()-interval '5 minutes'"))
        db.session.commit()
        # Before the automations, so a plan's new messages can be used straight away.
        grant_plan_messages()
        automate_bookings()
        automate_events()
        for _ in range(100):
            if not process_one():break
        refresh_catalog_statuses()
        send_low_message_emails()
