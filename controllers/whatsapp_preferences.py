import json
from urllib.parse import urlparse
from flask import Blueprint,request,jsonify
from sqlalchemy import text
from db.extensions import db
from services.vendor_access import require_vendor_permission
from services.whatsapp import phone
from services.whatsapp_automation import DEFAULTS,preferences,selected_template

READ_ONLY={'catalog','effective_booking_url','booking_code','sender_phone'}

whatsapp_preferences=Blueprint('whatsapp_preferences',__name__)


@whatsapp_preferences.route('/vendor/<int:vendor_id>/whatsapp/preferences',methods=['GET','PUT'])
@require_vendor_permission('account.manage')
def cafe_preferences(vendor_id):
    if request.method=='PUT':
        body=request.get_json(silent=True) or {}
        try:
            # Read-only fields the dashboard may echo back are ignored, not rejected.
            body={k:v for k,v in body.items() if k in DEFAULTS or k not in READ_ONLY}
            if set(body)-set(DEFAULTS):raise ValueError('Unknown preference')
            prefs={**preferences(vendor_id),**body}
            for key in ('confirmations','reminders','updates','promotions','booking_link'):
                if type(prefs[key]) is not bool:raise ValueError('Invalid switch value')
            if type(prefs['reminder_minutes']) is not int or not 5<=prefs['reminder_minutes']<=1440:raise ValueError('Reminder lead time must be 5–1440 minutes.')
            if not isinstance(prefs['booking_url'],str):raise ValueError('Invalid booking link')
            url=urlparse(prefs['booking_url'])
            if prefs['booking_url'] and (url.scheme!='https' or not url.hostname or url.username):raise ValueError('Use a public HTTPS booking link.')
            # Templates are managed by Hash. A legacy choice is kept only if it is still allowed.
            for key in ('confirmation_template','reminder_template','booking_template'):
                if prefs[key] and not selected_template(prefs[key]):prefs[key]=''
            old=preferences(vendor_id)
            reset=not old['confirmations'] and prefs['confirmations']
            db.session.execute(text('''INSERT INTO whatsapp_cafe_settings(vendor_id,preferences) VALUES(:v,CAST(:p AS jsonb))
                ON CONFLICT(vendor_id) DO UPDATE SET preferences=EXCLUDED.preferences,updated_at=now(),
                enabled_since=CASE WHEN :reset THEN now() ELSE whatsapp_cafe_settings.enabled_since END'''),dict(v=vendor_id,p=json.dumps(prefs),reset=reset))
            db.session.commit()
        except (ValueError,TypeError,AttributeError) as error:return jsonify(error=str(error) if isinstance(error,ValueError) and str(error) else 'Check the reminder time and booking link.'),400
    return jsonify(preferences(vendor_id))


@whatsapp_preferences.put('/vendor/<int:vendor_id>/whatsapp/contacts')
@require_vendor_permission('account.manage')
def contact_consent(vendor_id):
    body=request.get_json(silent=True) or {}
    try:
        p=phone(body.get('recipient'));note=body.get('consent_note','')
        if not isinstance(note,str) or not 3<=len(note.strip())<=500:raise ValueError()
        if any(type(body.get(k)) is not bool for k in ('service_consent','marketing_consent')):raise ValueError()
    except (ValueError,TypeError):return jsonify(error='Enter a valid mobile number, both consent choices and how the customer agreed.'),400
    db.session.execute(text('''INSERT INTO whatsapp_contacts(vendor_id,recipient,service_consent,marketing_consent,consent_note)
        VALUES(:v,:p,:s,:m,:n) ON CONFLICT(vendor_id,recipient) DO UPDATE SET service_consent=:s,marketing_consent=:m,consent_note=:n,updated_at=now()'''),
        dict(v=vendor_id,p=p,s=body['service_consent'],m=body['marketing_consent'],n=note.strip()))
    db.session.commit()
    return jsonify(saved=True)


@whatsapp_preferences.get('/vendor/<int:vendor_id>/whatsapp/contacts')
@require_vendor_permission('account.manage')
def contact_consent_status(vendor_id):
    try:p=phone(request.args.get('recipient'))
    except (ValueError,TypeError):return jsonify(error='Provide a country-code phone number.'),400
    row=db.session.execute(text('SELECT marketing_consent FROM whatsapp_contacts WHERE vendor_id=:v AND recipient=:p'),{'v':vendor_id,'p':p}).first()
    opted_out=bool(db.session.execute(text('SELECT 1 FROM whatsapp_optouts WHERE recipient=:p'),{'p':p}).first())
    return jsonify(marketing_consent=bool(row and row[0]),opted_out=opted_out)
