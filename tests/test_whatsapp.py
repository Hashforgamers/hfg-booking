"""Isolated PostgreSQL integration tests; no external messages or payments."""
import os
import sys
import json
import uuid
import types
import importlib
import hashlib
import hmac
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
import pytest
from flask import Flask,g,jsonify,request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from cryptography.fernet import Fernet

ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture
def wa(monkeypatch):
    uri=os.getenv('DESK_TEST_URI')
    if not uri:pytest.skip('DESK_TEST_URI required')
    schema='wa_test_'+uuid.uuid4().hex
    app=Flask(__name__);app.config.update(SQLALCHEMY_DATABASE_URI=uri,SQLALCHEMY_ENGINE_OPTIONS={'connect_args':{'options':f'-csearch_path={schema}'}},RAZORPAY_KEY_ID='test',RAZORPAY_KEY_SECRET='test_secret')
    db=SQLAlchemy(app)
    monkeypatch.setenv('WHATSAPP_CONFIG_KEY',Fernet.generate_key().decode());monkeypatch.setenv('SUPER_ADMIN_API_KEY','admin-test-key')
    services=types.ModuleType('services');services.__path__=[str(ROOT/'services')];monkeypatch.setitem(sys.modules,'services',services)
    controllers=types.ModuleType('controllers');controllers.__path__=[str(ROOT/'controllers')];monkeypatch.setitem(sys.modules,'controllers',controllers)
    ext=types.ModuleType('db.extensions');ext.db=db;monkeypatch.setitem(sys.modules,'db.extensions',ext)
    from functools import wraps
    def permission(*args):
        def decorate(fn):
            @wraps(fn)
            def wrapped(*args,**kwargs):
                if request.headers.get('X-Test-Vendor')!=str(kwargs['vendor_id']):return jsonify(error='denied'),403
                g.vendor_claims={};return fn(*args,**kwargs)
            return wrapped
        return decorate
    access=types.ModuleType('services.vendor_access');access.require_vendor_permission=permission;monkeypatch.setitem(sys.modules,access.__name__,access)
    for name in ('services.whatsapp','services.whatsapp_billing','services.whatsapp_automation','services.whatsapp_catalog','controllers.whatsapp_controller','controllers.whatsapp_payments','controllers.whatsapp_preferences','controllers.whatsapp_operations','controllers.whatsapp_campaigns'):
        monkeypatch.delitem(sys.modules,name,raising=False)
    module=importlib.import_module('controllers.whatsapp_controller');module.register_whatsapp(app)
    payments=importlib.import_module('controllers.whatsapp_payments');app.register_blueprint(payments.whatsapp_payments,url_prefix='/api')
    prefs=importlib.import_module('controllers.whatsapp_preferences');app.register_blueprint(prefs.whatsapp_preferences,url_prefix='/api')
    operations=importlib.import_module('controllers.whatsapp_operations');app.register_blueprint(operations.operations,url_prefix='/api')
    campaigns=importlib.import_module('controllers.whatsapp_campaigns');app.register_blueprint(campaigns.whatsapp_campaigns,url_prefix='/api')
    service=importlib.import_module('services.whatsapp');billing=importlib.import_module('services.whatsapp_billing')
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}'));db.session.execute(text('CREATE TABLE vendors(id integer primary key,cafe_name text,display_name text); INSERT INTO vendors(id,cafe_name) VALUES(1,\'Cafe One\'),(2,\'Cafe Two\')'));db.session.commit()
        db.session.execute(text((ROOT/'sql/20261116_whatsapp.sql').read_text()));db.session.execute(text((ROOT/'sql/20261205_whatsapp_managed_templates.sql').read_text()));db.session.execute(text((ROOT/'sql/20261226_whatsapp_pack_size.sql').read_text()));db.session.commit()
        billing.save_config(dict(ENABLED='true',PHONE_NUMBER_ID='123',API_VERSION='v27.0',ACCESS_TOKEN='secret-token',APP_SECRET='app-secret',VERIFY_TOKEN='verify-secret',PAYMENT_WEBHOOK_SECRET='pay-secret',PACK_PRICE_PAISE='10000',TEMPLATES=json.dumps([{'name':'hfg_update','language':'en','fields':['customer']}])) )
        client=app.test_client();headers={'X-Test-Vendor':'1'}
        client.put('/api/vendor/1/whatsapp/preferences',json={'updates':True},headers=headers)
        yield SimpleNamespace(db=db,client=client,service=service,billing=billing,payments=payments,headers=headers)
        db.session.rollback();db.session.execute(text(f'DROP SCHEMA {schema} CASCADE'));db.session.commit();db.session.remove();db.engine.dispose()


def message(key=None):
    return dict(idempotency_key=key or str(uuid.uuid4()),recipient='+919876543210',template='hfg_update',language='en',parameters=['Alex'],consent=True,consent_note='Customer opted in at desk on 16 Nov',purpose='updates')


def fund(wa,n=100):
    wa.billing.credit(1,n,'test:fund');wa.db.session.commit()


def balance(wa):
    return wa.db.session.execute(text('SELECT credits FROM whatsapp_wallet WHERE vendor_id=1')).scalar() or 0


def test_config_encrypted_and_admin_only(wa):
    assert wa.client.get('/api/admin/whatsapp/config').status_code==401
    result=wa.client.get('/api/admin/whatsapp/config',headers={'x-admin-key':'admin-test-key'})
    assert result.status_code==200 and 'secret-token' not in result.text
    assert 'secret-token' not in wa.db.session.execute(text('SELECT values_encrypted FROM whatsapp_config')).scalar()
    assert wa.client.get('/api/vendor/2/whatsapp',headers=wa.headers).status_code==403


def test_no_credit_no_send_and_idempotent_debit(wa):
    body=message()
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers).status_code==402
    fund(wa,1)
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers).status_code==202
    assert balance(wa)==0
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers).status_code==200
    assert balance(wa)==0
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).status_code==402


def test_failure_refunds_once_and_unknown_does_not_retry(wa,monkeypatch):
    fund(wa)
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=False,status_code=400,json=lambda:{}))
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).json['status']=='failed'
    assert balance(wa)==100
    assert not wa.service.process_one()
    def timeout(*a,**kw):raise wa.service.requests.Timeout()
    monkeypatch.setattr(wa.service.requests,'post',timeout)
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).json['status']=='unknown'
    assert balance(wa)==99
    assert not wa.service.process_one()


def webhook(wa,value):
    raw=json.dumps({'entry':[{'changes':[{'value':{'metadata':{'phone_number_id':'123'},**value}}]}]}).encode()
    sig='sha256='+hmac.new(b'app-secret',raw,hashlib.sha256).hexdigest()
    return wa.client.post('/api/whatsapp/webhook',data=raw,content_type='application/json',headers={'X-Hub-Signature-256':sig})


def test_webhook_signature_delivery_order_and_optout(wa,monkeypatch):
    assert wa.client.post('/api/whatsapp/webhook',json={}).status_code==403
    assert wa.client.get('/api/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=verify-secret&hub.challenge=123').text=='123'
    fund(wa);body=message()
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.1'}]}))
    wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers)
    for status in ('read','delivered','sent'):
        assert webhook(wa,{'statuses':[{'id':'wamid.1','status':status}]}).status_code==200
    assert wa.db.session.execute(text('SELECT status FROM whatsapp_outbox')).scalar()=='read'
    webhook(wa,{'messages':[{'from':'919876543210','text':{'body':'STOP'}}]})
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).status_code==409


def test_payment_requires_capture_amount_vendor_and_only_grants_once(wa):
    purchase=str(uuid.uuid4())
    wa.db.session.execute(text("INSERT INTO whatsapp_purchases(id,vendor_id,amount_paise,order_id) VALUES(:id,1,10000,'order_test')"),{'id':purchase});wa.db.session.commit()
    data=dict(status='authorized',order_id='order_test',currency='INR',amount=10000)
    client=SimpleNamespace(payment=SimpleNamespace(fetch=lambda _:data))
    with pytest.raises(ValueError):wa.billing.grant_purchase(client,'order_test','pay_test',1)
    wa.db.session.rollback();assert balance(wa)==0
    data['status']='captured';data['amount']=1
    with pytest.raises(ValueError):wa.billing.grant_purchase(client,'order_test','pay_test',1)
    wa.db.session.rollback();data['amount']=10000
    with pytest.raises(ValueError):wa.billing.grant_purchase(client,'order_test','pay_test',2)
    wa.db.session.rollback()
    wa.billing.grant_purchase(client,'order_test','pay_test',1)
    wa.billing.grant_purchase(client,'order_test','pay_test',1)
    assert balance(wa)==100


def test_preferences_and_promotion_consent(wa):
    fund(wa)
    assert wa.client.put('/api/vendor/1/whatsapp/preferences',json={'reminders':True,'reminder_minutes':0},headers=wa.headers).status_code==400
    assert wa.client.put('/api/vendor/1/whatsapp/preferences',json={'promotions':True},headers=wa.headers).status_code==200
    body=message();body['purpose']='promotions'
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers).status_code==409
    assert wa.client.put('/api/vendor/1/whatsapp/contacts',json=dict(recipient=body['recipient'],service_consent=False,marketing_consent=True,consent_note='Explicit promotion opt-in today'),headers=wa.headers).status_code==200
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers).status_code==202


def test_automation_consent_timing_idempotency_and_booking_link(wa):
    from services.whatsapp_automation import automate_bookings
    fund(wa)
    wa.billing.save_config({'TEMPLATES':json.dumps([
        {'name':'hfg_update','language':'en','fields':['customer']},
        {'name':'hfg_book','language':'en','fields':['cafe','booking_url']}])})
    wa.db.session.execute(text('''
        CREATE TABLE available_games(id integer, vendor_id integer, game_name text DEFAULT 'PC');
        CREATE TABLE users(id integer,name text);
        CREATE TABLE contact_info(parent_id integer,parent_type text,phone text);
        CREATE TABLE slots(id integer,start_time time,end_time time);
        CREATE TABLE bookings(id integer,game_id integer,user_id integer,slot_id integer,custom_start_time time,status text,created_at timestamptz,squad_details json,custom_end_time time,updated_at timestamptz);
        CREATE TABLE transactions(id integer,booking_id integer,vendor_id integer,booked_date date,source_channel text DEFAULT 'dashboard',
        amount float DEFAULT 60,total_with_tax float DEFAULT 0,settlement_status text DEFAULT 'completed',payment_use_case text DEFAULT 'upi',
        mode_of_payment text DEFAULT 'upi',created_at timestamp DEFAULT (now() AT TIME ZONE 'UTC'),updated_at timestamp DEFAULT (now() AT TIME ZONE 'UTC'));
        INSERT INTO available_games VALUES(1,1),(2,2);
        INSERT INTO users VALUES(1,'Alex'),(2,'Unsubscribed');
        INSERT INTO contact_info VALUES(1,'user','9876543210'),(2,'user','9876543211');
        INSERT INTO slots VALUES(1,((now() AT TIME ZONE 'Asia/Kolkata')+interval '30 minutes')::time);
        INSERT INTO bookings VALUES(1,1,1,1,NULL,'confirmed',now()+interval '1 second'),(2,1,2,1,NULL,'confirmed',now()+interval '1 second');
        INSERT INTO transactions VALUES(1,1,1,((now() AT TIME ZONE 'Asia/Kolkata')+interval '30 minutes')::date),(2,2,1,((now() AT TIME ZONE 'Asia/Kolkata')+interval '30 minutes')::date);
    '''));wa.db.session.commit()
    prefs=dict(confirmations=True,reminders=True,confirmation_template='hfg_update:en',reminder_template='hfg_update:en',reminder_minutes=60,booking_link=True,booking_template='hfg_book:en',booking_url='https://hashforgamers.com/cafes/1')
    assert wa.client.put('/api/vendor/1/whatsapp/preferences',json=prefs,headers=wa.headers).status_code==200
    assert wa.client.put('/api/vendor/1/whatsapp/contacts',json=dict(recipient='+919876543210',service_consent=True,marketing_consent=False,consent_note='Service opt-in today'),headers=wa.headers).status_code==200
    assert wa.client.put('/api/vendor/1/whatsapp/contacts',json=dict(recipient='9876543211',service_consent=False,marketing_consent=False,consent_note='Asked us not to message'),headers=wa.headers).status_code==200
    automate_bookings();automate_bookings()
    assert balance(wa)==98
    assert wa.db.session.execute(text('SELECT count(*) FROM whatsapp_outbox')).scalar()==2
    msg={'id':'inbound-1','from':'919876543210','text':{'body':'BOOK 1'}}
    assert webhook(wa,{'messages':[msg]}).status_code==200
    assert webhook(wa,{'messages':[msg]}).status_code==200
    assert balance(wa)==97
    # Wrong cafe has no enabled booking handler, and cannot spend cafe 1's wallet.
    msg={'id':'inbound-2','from':'919876543210','text':{'body':'BOOK 2'}}
    assert webhook(wa,{'messages':[msg]}).status_code==200
    assert balance(wa)==97


def test_payment_webhook_replay_and_invalid_signature(wa,monkeypatch):
    pid=str(uuid.uuid4())
    wa.db.session.execute(text("INSERT INTO whatsapp_purchases(id,vendor_id,amount_paise,order_id) VALUES(:id,1,10000,'order_hook')"),{'id':pid});wa.db.session.commit()
    client=SimpleNamespace(payment=SimpleNamespace(fetch=lambda _:dict(status='captured',order_id='order_hook',currency='INR',amount=10000)))
    monkeypatch.setattr(wa.payments,'gateway',lambda:(client,'key'))
    raw=json.dumps({'event':'payment.captured','payload':{'payment':{'entity':{'id':'pay_hook','order_id':'order_hook'}}}}).encode()
    url='/api/whatsapp/payment-webhook'
    assert wa.client.post(url,data=raw,content_type='application/json').status_code==403
    sig=hmac.new(b'pay-secret',raw,hashlib.sha256).hexdigest()
    for _ in range(2):assert wa.client.post(url,data=raw,content_type='application/json',headers={'X-Razorpay-Signature':sig}).status_code==200
    assert balance(wa)==100


def test_disabling_rule_refunds_queued_message(wa,monkeypatch):
    fund(wa)
    # Meta rate-limits the first attempt, so the message stays queued for a retry.
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=False,status_code=429))
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).json['status']=='queued'
    assert balance(wa)==99
    wa.db.session.execute(text("UPDATE whatsapp_outbox SET next_attempt=now()"));wa.db.session.commit()
    wa.client.put('/api/vendor/1/whatsapp/preferences',json={'updates':False},headers=wa.headers)
    def must_not_send(*a,**kw):raise AssertionError('Disabled messages must not reach Meta')
    monkeypatch.setattr(wa.service.requests,'post',must_not_send)
    wa.service.process_one()
    assert balance(wa)==100
    assert wa.db.session.execute(text('SELECT status FROM whatsapp_outbox')).scalar()=='suppressed'


def test_failed_delivery_callback_refunds_only_once(wa,monkeypatch):
    fund(wa)
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.fail'}]}))
    wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers)
    assert balance(wa)==99
    for _ in range(2):assert webhook(wa,{'statuses':[{'id':'wamid.fail','status':'failed'}]}).status_code==200
    assert balance(wa)==100


def test_failed_delivery_says_why(wa,monkeypatch):
    fund(wa)
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.fail'}]}))
    wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers)
    webhook(wa,{'statuses':[{'id':'wamid.fail','status':'failed','errors':[{'code':131042}]}]})
    error=wa.db.session.execute(text('SELECT error FROM whatsapp_outbox')).scalar()
    assert 'billing' in error and '131042' in error
    from controllers.whatsapp_controller import failure_reason
    assert failure_reason({})=='WhatsApp delivery failed.'
    assert failure_reason({'errors':[{'code':999}]})=='WhatsApp delivery failed. (Meta code 999)'


def test_operations_report_is_authenticated_and_uses_paid_revenue(wa):
    url='/api/admin/whatsapp/operations'
    assert wa.client.get(url).status_code==401
    fund(wa)
    wa.db.session.execute(text("INSERT INTO whatsapp_purchases(id,vendor_id,amount_paise,status,paid_at) VALUES(:id,1,10000,'paid',now())"),{'id':str(uuid.uuid4())});wa.db.session.commit()
    data=wa.client.get(url,headers={'x-admin-key':'admin-test-key'}).json
    assert data['purchases']=={'packs':1,'revenue_paise':10000}
    assert data['credits']['balance']==100
    assert data['cafes'][0]['cafe_name']=='Cafe One'
    assert wa.client.get(url+'?days=1000',headers={'x-admin-key':'admin-test-key'}).status_code==400


def test_read_only_validation_and_meta_costs(wa,monkeypatch):
    import controllers.whatsapp_operations as operations
    wa.billing.save_config({'WABA_ID':'456'})
    calls=[]
    def get(url,**kwargs):
        calls.append(url)
        if url.endswith('/123'):body={'id':'123','verified_name':'Hash for Gamers','display_phone_number':'123','quality_rating':'GREEN'}
        elif url.endswith('/phone_numbers'):body={'data':[{'id':'123'}]}
        elif url.endswith('/message_templates'):body={'data':[{'name':'hfg_update','language':'en','status':'APPROVED'}]}
        elif url.endswith('/pricing_analytics'):body={'data':[{'data_points':[{'start':1,'end':2,'pricing_category':'UTILITY','volume':3,'cost':'1.25'}]}]}
        elif 'razorpay' in url:body={'items':[]}
        else:body={'name':'HFG','currency':'INR'}
        return SimpleNamespace(ok=True,json=lambda:body)
    monkeypatch.setattr(operations.requests,'get',get)
    headers={'x-admin-key':'admin-test-key'}
    response=wa.client.post('/api/admin/whatsapp/validate',headers=headers)
    assert response.status_code==200
    assert all(c['status']=='passed' for c in response.json['checks'][:4])
    assert 'secret-token' not in response.text and 'app-secret' not in response.text
    report=wa.client.get('/api/admin/whatsapp/meta-report',headers=headers).json
    assert report['cost']=='1.25' and report['balance'] is None
    assert report['currency']=='INR'
    monkeypatch.setattr(operations.requests,'get',lambda *a,**kw:SimpleNamespace(ok=False,status_code=401))
    failed=wa.client.get('/api/admin/whatsapp/meta-report',headers=headers)
    assert failed.status_code==502 and 'cost' not in failed.json


def test_webhook_evidence_and_old_api_version(wa):
    headers={'x-admin-key':'admin-test-key'}
    assert wa.client.put('/api/admin/whatsapp/config',headers=headers,json={'API_VERSION':'v1.0'}).status_code==400
    webhook(wa,{'statuses':[]})
    body=wa.client.get('/api/admin/whatsapp/operations',headers=headers).json
    assert body['webhook_checks'][0]['name']=='meta_signed_callback'
    assert body['webhook_checks'][0]['current'] is True
    wa.billing.save_config({'VERIFY_TOKEN':'rotated-token'})
    body=wa.client.get('/api/admin/whatsapp/operations',headers=headers).json
    assert body['webhook_checks'][0]['current'] is False


BOOKING_TABLES='''
    CREATE TABLE available_games(id integer, vendor_id integer, game_name text DEFAULT 'PC');
    CREATE TABLE users(id integer,name text);
    CREATE TABLE contact_info(parent_id integer,parent_type text,phone text);
    CREATE TABLE slots(id integer,start_time time,end_time time);
    CREATE TABLE bookings(id integer,game_id integer,user_id integer,slot_id integer,custom_start_time time,status text,created_at timestamptz,squad_details json,custom_end_time time,updated_at timestamptz);
    CREATE TABLE transactions(id integer,booking_id integer,vendor_id integer,booked_date date,source_channel text DEFAULT 'dashboard',
        amount float DEFAULT 60,total_with_tax float DEFAULT 0,settlement_status text DEFAULT 'completed',payment_use_case text DEFAULT 'upi',
        mode_of_payment text DEFAULT 'upi',created_at timestamp DEFAULT (now() AT TIME ZONE 'UTC'),updated_at timestamp DEFAULT (now() AT TIME ZONE 'UTC'));
    INSERT INTO available_games VALUES(1,1);
    INSERT INTO slots VALUES(1,((now() AT TIME ZONE 'Asia/Kolkata')+interval '30 minutes')::time);
'''


def add_booking(wa,booking,name,phone_number):
    wa.db.session.execute(text('''INSERT INTO users VALUES(:b,:n);INSERT INTO contact_info VALUES(:b,'user',:p);
        INSERT INTO bookings VALUES(:b,1,:b,1,NULL,'confirmed',now()+interval '1 second');
        INSERT INTO transactions VALUES(:b,:b,1,((now() AT TIME ZONE 'Asia/Kolkata')+interval '30 minutes')::date)'''),dict(b=booking,n=name,p=phone_number))
    wa.db.session.commit()


def sync_all_approved(wa,monkeypatch):
    """Hash clicks "Create and sync templates": missing ones are submitted, then Meta approves them."""
    import controllers.whatsapp_operations as operations
    from services import whatsapp_catalog as catalog
    wa.billing.save_config({'WABA_ID':'456','TEMPLATES':'[]','DISPLAY_PHONE':'+91 90000 00000'})
    created=[]
    monkeypatch.setattr(operations.requests,'get',lambda url,**kw:SimpleNamespace(ok=True,json=lambda:{'data':[]}))
    def post(url,json=None,**kw):
        created.append(json);return SimpleNamespace(ok=True,status_code=200,json=lambda:{'id':'1','status':'PENDING'})
    monkeypatch.setattr(operations.requests,'post',post)
    headers={'x-admin-key':'admin-test-key'}
    assert wa.client.post('/api/admin/whatsapp/catalog/sync').status_code==401
    body=wa.client.post('/api/admin/whatsapp/catalog/sync',headers=headers).json
    assert {m['status'] for m in body['messages']}=={'PENDING'} and not any(m['ready'] for m in body['messages'])
    assert sorted(c['name'] for c in created)==sorted(e['template'] for e in catalog.CATALOG.values())
    assert all('{{' in c['components'][0]['text'] and c['components'][0]['example']['body_text'] for c in created)
    approved={'data':[{'name':e['template'],'language':'en','status':'APPROVED'} for e in catalog.CATALOG.values()]}
    monkeypatch.setattr(operations.requests,'get',lambda url,**kw:SimpleNamespace(ok=True,json=lambda:approved))
    body=wa.client.post('/api/admin/whatsapp/catalog/sync',headers=headers).json
    assert all(m['ready'] for m in body['messages'])


def test_cafe_needs_no_template_setup(wa,monkeypatch):
    status=wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json
    assert status['catalog'] and not any(c['ready'] for c in status['catalog'])
    assert status['preferences']['confirmations'] and status['preferences']['reminders'] and status['preferences']['booking_link']
    assert status['booking_url']=='https://www.hashforgamers.com/book/cafe-one-1' and status['booking_code']=='BOOK 1'
    sync_all_approved(wa,monkeypatch)
    status=wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json
    assert all(c['ready'] for c in status['catalog']) and status['sender_phone']=='919000000000'
    assert 'Cafe One' in next(c['preview'] for c in status['catalog'] if c['kind']=='confirmation')
    # Saving echoes read-only fields back without errors and never asks for templates.
    assert wa.client.put('/api/vendor/1/whatsapp/preferences',json={**status['preferences'],'catalog':[],'reminder_minutes':30},headers=wa.headers).status_code==200
    fund(wa)
    sent=[]
    monkeypatch.setattr(wa.service.requests,'post',lambda url,json=None,**kw:(sent.append(json),SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.s'+str(len(sent))}]}))[1])
    body=dict(idempotency_key=str(uuid.uuid4()),kind='update',recipient='98765 43210',customer_name='Alex Kumar',
              message='Your PC is ready.\nSee you!',consent=True,consent_note='Customer asked at the desk')
    result=wa.client.post('/api/vendor/1/whatsapp/messages',json=body,headers=wa.headers)
    assert result.status_code==202 and result.json['status']=='sent'
    assert sent[-1]['to']=='919876543210' and sent[-1]['template']['name']=='hash_visit_update_v2'
    assert [p['text'] for p in sent[-1]['template']['components'][0]['parameters']]==['Cafe One','Alex','Your PC is ready. See you!']
    # Offers are off by default; turning them on and ticking consent in the form is enough.
    offer=dict(body,idempotency_key=str(uuid.uuid4()),kind='promotion',message='20% off this weekend')
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=offer,headers=wa.headers).status_code==409
    wa.client.put('/api/vendor/1/whatsapp/preferences',json={'promotions':True},headers=wa.headers)
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=offer,headers=wa.headers).status_code==202
    assert sent[-1]['template']['components'][1]==dict(type='button',sub_type='url',index='0',parameters=[dict(type='text',text='cafe-one-1')])
    assert len(sent[-1]['template']['components'][0]['parameters'])==3
    assert balance(wa)==98


def test_booking_updates_start_with_first_pack_and_respect_revocation(wa,monkeypatch):
    from services.whatsapp_automation import automate_bookings
    wa.db.session.execute(text('DELETE FROM whatsapp_cafe_settings'));wa.db.session.commit()
    sync_all_approved(wa,monkeypatch)
    wa.db.session.execute(text(BOOKING_TABLES));wa.db.session.commit()
    fund(wa)
    automate_bookings()  # first run only starts the cafe on the defaults
    assert wa.db.session.execute(text('SELECT count(*) FROM whatsapp_cafe_settings WHERE vendor_id=1')).scalar()==1
    add_booking(wa,1,'Alex Kumar','9876543210');add_booking(wa,2,'Sam','9876543211')
    wa.client.put('/api/vendor/1/whatsapp/contacts',json=dict(recipient='9876543211',service_consent=False,marketing_consent=False,consent_note='Asked us not to message'),headers=wa.headers)
    automate_bookings();automate_bookings()
    rows=wa.db.session.execute(text("SELECT recipient,template,parameters FROM whatsapp_outbox ORDER BY template")).all()
    assert [(r[0],r[1]) for r in rows]==[('919876543210','hash_desk_booking_confirmed_v2'),('919876543210','hash_session_reminder_v2')]
    confirmation=rows[0][2]
    assert confirmation[0]=='Cafe One' and confirmation[1]=='Alex' and confirmation[3].endswith(('AM','PM')) and confirmation[4:]==['PC','1','cafe-one-1']
    assert balance(wa)==98
    msg={'id':'inbound-9','from':'919876543299','text':{'body':'book #1'}}
    assert webhook(wa,{'messages':[msg]}).status_code==200
    link=wa.db.session.execute(text("SELECT parameters FROM whatsapp_outbox WHERE purpose='booking_link'")).scalar()
    assert link==['Cafe One','cafe-one-1']


def test_admin_catalog_overrides_are_validated(wa):
    headers={'x-admin-key':'admin-test-key'}
    assert wa.client.put('/api/admin/whatsapp/config',headers=headers,json={'CATALOG':json.dumps({'confirmation':{'fields':['password']}})}).status_code==400
    assert wa.client.put('/api/admin/whatsapp/config',headers=headers,json={'CATALOG':json.dumps({'confirmation':{'template':'our_confirm','fields':['customer','date and time']}})}).status_code==200
    view=wa.client.get('/api/admin/whatsapp/catalog',headers=headers).json['messages']
    assert next(m for m in view if m['kind']=='confirmation')['template']=='our_confirm'


def test_campaign_checks_numbers_before_charging(wa,monkeypatch):
    sync_all_approved(wa,monkeypatch)
    sent=[]
    monkeypatch.setattr(wa.service.requests,'post',lambda url,json=None,**kw:(sent.append(json),SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.c'+str(len(sent))}]}))[1])
    wa.db.session.execute(text("INSERT INTO whatsapp_optouts(recipient) VALUES('919811111111')"))
    wa.db.session.execute(text("INSERT INTO whatsapp_undeliverable(recipient,reason) VALUES('919822222222','test')"));wa.db.session.commit()
    recipients=[{'phone':'98123 45678','name':'Asha Rao'},{'phone':'+91 98123 45678','name':'Asha again'},{'phone':'12345','name':'Bad'},
                {'phone':'5123456789','name':'Landline'},{'phone':'9999999999','name':'Fake'},{'phone':'9811111111','name':'Stopped'},
                {'phone':'9822222222','name':'Not on WhatsApp'},{'phone':'9833333333','name':'Vik'}]
    check=wa.client.post('/api/vendor/1/whatsapp/campaigns/check',json={'recipients':recipients},headers=wa.headers).json
    assert check['total']==8 and check['will_send']==2
    assert {s['reason']:s['count'] for s in check['skipped']}=={'invalid':3,'duplicate':1,'opted_out':1,'undeliverable':1}
    assert balance(wa)==0 and not sent
    body=dict(idempotency_key=str(uuid.uuid4()),name='Weekend offer',message='Get 20% off this weekend.',recipients=recipients,consent=True)
    result=wa.client.post('/api/vendor/1/whatsapp/campaigns',json=body,headers=wa.headers)
    assert result.status_code==402 and 'needs 2 credits' in result.json['error']
    fund(wa,5)
    result=wa.client.post('/api/vendor/1/whatsapp/campaigns',json=body,headers=wa.headers)
    assert result.status_code==202 and result.json['queued']==2 and balance(wa)==3
    assert sorted(m['to'] for m in sent)==['919812345678','919833333333']
    assert sent[0]['template']['name']=='hash_cafe_campaign_v2' and sent[0]['template']['components'][0]['parameters'][1]['text'] in ('Asha','Vik')
    # Same click again does not charge twice; a new campaign today skips the same gamers.
    assert wa.client.post('/api/vendor/1/whatsapp/campaigns',json=body,headers=wa.headers).json['already_sent'] is True
    again=wa.client.post('/api/vendor/1/whatsapp/campaigns/check',json={'recipients':recipients},headers=wa.headers).json
    assert again['will_send']==0 and {s['reason']:s['count'] for s in again['skipped']}['recent']==2
    listed=wa.client.get('/api/vendor/1/whatsapp/campaigns',headers=wa.headers).json
    assert listed['campaigns'][0]['queued']==2 and listed['campaigns'][0]['sent']==2 and listed['presets']
    assert wa.client.get('/api/vendor/1/whatsapp/preferences',headers=wa.headers).json['promotions'] is True


def test_unreachable_number_is_remembered(wa,monkeypatch):
    fund(wa)
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.dead'}]}))
    wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers)
    webhook(wa,{'statuses':[{'id':'wamid.dead','status':'failed','recipient_id':'919876543210','errors':[{'code':131026}]}]})
    assert balance(wa)==100
    result=wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers)
    assert result.status_code==409 and balance(wa)==100
    # One failed message is enough: the number stays skipped until the gamer writes to Hash.
    wa.db.session.execute(text("UPDATE whatsapp_undeliverable SET created_at=now()-interval '1 year'"));wa.db.session.commit()
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).status_code==409
    webhook(wa,{'messages':[{'id':'hi','from':'919876543210','text':{'body':'Hello'}}]})
    monkeypatch.setattr(wa.service.requests,'post',lambda *a,**kw:SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.alive'}]}))
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=message(),headers=wa.headers).status_code==202


def test_dispatcher_unlocks_approved_templates(wa,monkeypatch):
    import controllers.whatsapp_operations as operations
    from services import whatsapp_automation,whatsapp_catalog as catalog
    monkeypatch.setattr(whatsapp_automation,'automate_bookings',lambda:None)
    calls=[];state={'rows':[],'down':False}
    def get(url,**kw):
        calls.append(url)
        if state['down']:raise operations.requests.ConnectionError('secret-token')
        return SimpleNamespace(ok=True,json=lambda:{'data':state['rows']})
    def post(*args,**kw):raise AssertionError('the dispatcher must never submit templates')
    monkeypatch.setattr(operations.requests,'get',get);monkeypatch.setattr(operations.requests,'post',post)
    def dispatch():
        result=wa.client.application.test_cli_runner().invoke(args=['whatsapp-dispatch'])
        assert result.exit_code==0,result.output
    def age(minutes):
        wa.db.session.execute(text("UPDATE whatsapp_provider_checks SET observed_at=now()-make_interval(mins=>:m) WHERE name='template_status'"),{'m':minutes});wa.db.session.commit()
    dispatch();assert calls==[]  # no WABA ID saved yet
    wa.billing.save_config({'WABA_ID':'456','TEMPLATES':'[]'})
    state['rows']=[{'name':e['template'],'language':'en','status':'PENDING'} for e in catalog.CATALOG.values()]
    dispatch();assert len(calls)==1 and not catalog.ready('update')
    state['rows']=[dict(r,status='APPROVED') for r in state['rows']]
    dispatch();assert len(calls)==1  # throttled
    age(6);state['down']=True;dispatch();dispatch()
    assert len(calls)==2 and not catalog.ready('update')  # an outage neither crashes nor hammers Meta
    age(6);state['down']=False;dispatch()
    assert len(calls)==3 and catalog.ready('update')
    age(6);dispatch();assert len(calls)==3  # all approved: slow schedule
    age(361);state['rows']=[dict(r,status='PAUSED') if r['name']=='hash_visit_update_v2' else r for r in state['rows']];dispatch()
    assert len(calls)==4 and not catalog.ready('update')
    names=[r['name'] for r in wa.client.get('/api/admin/whatsapp/operations',headers={'x-admin-key':'admin-test-key'}).json['webhook_checks']]
    assert 'template_status' not in names


def test_status_check_keeps_the_submission_error(wa,monkeypatch):
    import controllers.whatsapp_operations as operations
    from services import whatsapp_catalog as catalog
    wa.billing.save_config({'WABA_ID':'456','TEMPLATES':'[]'})
    monkeypatch.setattr(operations.requests,'get',lambda url,**kw:SimpleNamespace(ok=True,json=lambda:{'data':[]}))
    monkeypatch.setattr(operations.requests,'post',lambda url,**kw:SimpleNamespace(ok=False,status_code=400,json=lambda:{'error':{'message':'Body is not allowed'}}))
    wa.client.post('/api/admin/whatsapp/catalog/sync',headers={'x-admin-key':'admin-test-key'})
    assert operations.refresh_catalog_statuses()
    row=catalog.statuses()['update'];assert row['status']=='ERROR' and row['detail']=='Body is not allowed'


def test_template_bodies_have_enough_fixed_words(wa):
    """Meta rejects templates with too many variables for their length, or a variable at either end."""
    import re
    from services import whatsapp_catalog as catalog
    for kind,item in catalog.CATALOG.items():
        body=item['body'];variables=re.findall(r'\{\{\d+\}\}',body)
        words=re.findall(r'[A-Za-z]+',re.sub(r'\{\{\d+\}\}','',body))
        assert len(variables)==len([f for f in item['fields'] if f!='booking_path']),kind
        assert ('booking_path' in item['fields'])==bool(item['button']) and len(item['button'] or '')<=25,kind
        assert len(words)>=2*len(variables)+1,kind
        assert not body.startswith('{{') and not body.endswith('}}'),kind


def test_walk_in_starting_now_gets_one_confirmation(wa,monkeypatch):
    from services.whatsapp_automation import automate_bookings
    sync_all_approved(wa,monkeypatch)
    wa.db.session.execute(text(BOOKING_TABLES));wa.db.session.commit()
    fund(wa)
    for booking in (1,2,3,4):add_booking(wa,booking,'Alex',f'987654321{booking}')
    # 1: walk-in already in session, 2: booked for now but not started, 3: kiosk continuation, 4: booked long ago.
    wa.db.session.execute(text("""UPDATE whatsapp_cafe_settings SET enabled_since=now()-interval '1 day';
        UPDATE slots SET start_time=((now() AT TIME ZONE 'Asia/Kolkata')-interval '1 minute')::time;
        UPDATE transactions SET booked_date=(now() AT TIME ZONE 'Asia/Kolkata')::date;
        UPDATE bookings SET created_at=now()-interval '1 minute';
        UPDATE bookings SET status='checked_in' WHERE id IN (1,3,4);
        UPDATE bookings SET squad_details='{"continuation_of_booking_id": 1}' WHERE id=3;
        UPDATE bookings SET created_at=now()-interval '2 hours' WHERE id=4"""));wa.db.session.commit()
    automate_bookings();automate_bookings()
    rows=wa.db.session.execute(text('SELECT recipient,purpose FROM whatsapp_outbox ORDER BY recipient')).all()
    assert [tuple(r) for r in rows]==[('919876543211','confirmations'),('919876543212','confirmations')]
    sent=[]
    monkeypatch.setattr(wa.service.requests,'post',lambda url,json=None,**kw:(sent.append(json['to']),SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.w'+json['to']}]}))[1])
    while wa.service.process_one():pass
    assert sorted(sent)==['919876543211','919876543212']  # not expired just because the session started


def test_demo_cafe_only_messages_test_numbers(wa,monkeypatch):
    monkeypatch.setenv('DEMO_VENDOR_IDS','1');monkeypatch.setenv('DEMO_WHATSAPP_TEST_NUMBERS',' 98765 43210, bad')
    sync_all_approved(wa,monkeypatch);fund(wa)
    sent=[]
    monkeypatch.setattr(wa.service.requests,'post',lambda url,json=None,**kw:(sent.append(json['to']),SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.d'}]}))[1])
    def send(number):
        return wa.client.post('/api/vendor/1/whatsapp/messages',headers=wa.headers,json=dict(idempotency_key=str(uuid.uuid4()),kind='update',
            recipient=number,message='Your PC is ready.',consent=True,consent_note='Customer asked at the desk')).json
    assert send('+91 98765 43210')['status']=='sent'
    blocked=send('9876543211')
    assert blocked['status']=='suppressed' and 'demo cafe' in blocked['error']
    assert sent==['919876543210'] and balance(wa)==99
    monkeypatch.delenv('DEMO_WHATSAPP_TEST_NUMBERS')
    assert send('9876543210')['status']=='suppressed'


EVENT_TABLES="""
    CREATE TABLE gamer_memberships(id integer,vendor_id integer,user_id integer,plan jsonb,starts_on date,ends_on date,price integer,status text DEFAULT 'active',created_at timestamptz DEFAULT now());
    CREATE TABLE cafe_passes(id integer,vendor_id integer,name text,price float);
    CREATE TABLE user_passes(id integer,user_id integer,cafe_pass_id integer,purchased_at timestamp,is_active boolean,valid_from date,valid_to date);
    CREATE TABLE monthly_credit_accounts(id integer,vendor_id integer,user_id integer,outstanding_amount float,is_active boolean,customer_name text,whatsapp_number text,phone_number text);
    CREATE TABLE monthly_credit_ledgers(id integer,account_id integer,entry_type text,amount float,due_date date);
"""


def events(wa,monkeypatch,**prefs):
    """Approved templates, credits, the event tables and the events module, with daytime hours ignored."""
    sync_all_approved(wa,monkeypatch);fund(wa)
    wa.db.session.execute(text(BOOKING_TABLES+EVENT_TABLES));wa.db.session.commit()
    if prefs:assert wa.client.put('/api/vendor/1/whatsapp/preferences',json=prefs,headers=wa.headers).status_code==200
    monkeypatch.delitem(sys.modules,'services.whatsapp_events',raising=False)
    module=importlib.import_module('services.whatsapp_events')
    monkeypatch.setattr(module,'DAYTIME',range(24))
    return module


def outbox(wa):
    return [tuple(r) for r in wa.db.session.execute(text('SELECT template,parameters FROM whatsapp_outbox ORDER BY template,parameters::text'))]


def test_new_event_messages_start_off(wa,monkeypatch):
    module=events(wa,monkeypatch)
    add_booking(wa,1,'Alex','9876543210')
    wa.db.session.execute(text("UPDATE bookings SET status='cancelled',updated_at=now()"));wa.db.session.commit()
    module.automate_events()
    assert outbox(wa)==[]


def test_online_and_multi_slot_bookings_get_one_message_each(wa,monkeypatch):
    from services.whatsapp_automation import automate_bookings
    events(wa,monkeypatch,reminders=False)
    wa.db.session.execute(text("UPDATE whatsapp_cafe_settings SET enabled_since=now()-interval '1 day'"))
    add_booking(wa,1,'Alex','9876543210')
    # Alex's second hour of the same visit is stored as another booking.
    wa.db.session.execute(text("""UPDATE slots SET end_time=start_time+interval '1 hour';
        INSERT INTO slots SELECT 2,end_time,end_time+interval '1 hour' FROM slots WHERE id=1;
        INSERT INTO bookings SELECT 2,1,1,2,NULL,status,created_at FROM bookings WHERE id=1;
        INSERT INTO transactions SELECT 2,2,1,booked_date FROM transactions WHERE id=1;
        UPDATE transactions SET source_channel='app'"""));wa.db.session.commit()
    automate_bookings();automate_bookings()
    rows=outbox(wa)
    assert len(rows)==1 and rows[0][0]=='hash_web_booking_confirmed_v2' and rows[0][1][:2]==['Cafe One','Alex'] and rows[0][1][5]=='1'


def test_messages_use_the_display_name(wa,monkeypatch):
    from services.whatsapp_automation import automate_bookings
    module=events(wa,monkeypatch,cancellations=True)
    sent=[]
    monkeypatch.setattr(wa.service.requests,'post',lambda url,json=None,**kw:(sent.append(json),SimpleNamespace(ok=True,json=lambda:{'messages':[{'id':'wamid.d'+str(len(sent))}]}))[1])
    wa.db.session.execute(text("UPDATE vendors SET display_name=' Neon Arena ' WHERE id=1"))
    wa.db.session.execute(text("UPDATE whatsapp_cafe_settings SET enabled_since=now()-interval '1 day'"))
    for booking in (1,2):add_booking(wa,booking,'Alex',f'987654321{booking}')
    wa.db.session.execute(text("UPDATE bookings SET status='cancelled',updated_at=now() WHERE id=2"));wa.db.session.commit()

    status=wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json
    assert status['cafe_name']=='Neon Arena' and status['booking_url'].endswith('/book/neon-arena-1')
    assert all('Neon Arena' in c['preview'] and 'Cafe One' not in c['preview'] for c in status['catalog'])

    automate_bookings();module.automate_events()
    assert webhook(wa,{'messages':[{'id':'inbound-dn','from':'919876543213','text':{'body':'BOOK 1'}}]}).status_code==200
    update=dict(idempotency_key=str(uuid.uuid4()),recipient='9876543214',kind='update',message='We are open till 2 AM.',consent=True,consent_note='Customer opted in at desk')
    assert wa.client.post('/api/vendor/1/whatsapp/messages',json=update,headers=wa.headers).status_code==202
    campaign=dict(idempotency_key=str(uuid.uuid4()),name='Weekend',message='Get 20% off.',recipients=[{'phone':'9876543215','name':'Vik'}],consent=True)
    assert wa.client.post('/api/vendor/1/whatsapp/campaigns',json=campaign,headers=wa.headers).status_code==202
    rows=wa.db.session.execute(text('SELECT purpose,parameters FROM whatsapp_outbox')).all()
    assert {r[0] for r in rows}>={'confirmations','reminders','cancellations','booking_link','updates'} and len(rows)==6
    assert all(r[1][0]=='Neon Arena' for r in rows)


def test_blank_display_name_falls_back_to_the_registered_name(wa):
    wa.db.session.execute(text("UPDATE vendors SET display_name='  ' WHERE id=1"));wa.db.session.commit()
    assert wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json['cafe_name']=='Cafe One'


def test_cancellation_is_sent_once_for_upcoming_bookings(wa,monkeypatch):
    module=events(wa,monkeypatch,cancellations=True)
    for booking in (1,2,3):add_booking(wa,booking,'Alex',f'987654321{booking}')
    # 1 was just cancelled, 2 was cancelled long ago, 3 is still on.
    wa.db.session.execute(text("""UPDATE bookings SET status='cancelled',updated_at=now() WHERE id=1;
        UPDATE bookings SET status='cancelled',updated_at=now()-interval '3 hours' WHERE id=2"""));wa.db.session.commit()
    module.automate_events();module.automate_events()
    rows=outbox(wa)
    assert [(t,p[4]) for t,p in rows]==[('hash_booking_cancelled_v2','1')] and balance(wa)==99


def test_bill_covers_the_visit_once_it_is_over_and_paid(wa,monkeypatch):
    module=events(wa,monkeypatch,invoices=True)
    add_booking(wa,1,'Alex','9876543210')
    day=module.datetime(2026,12,20,18,0)
    wa.db.session.execute(text("""UPDATE slots SET start_time='14:00',end_time='15:00';INSERT INTO slots VALUES(2,'15:00','16:00');
        INSERT INTO bookings SELECT 2,1,1,2,NULL,'checked_in',created_at FROM bookings WHERE id=1;
        INSERT INTO transactions(id,booking_id,vendor_id,amount,payment_use_case,settlement_status) VALUES(2,2,1,1200.5,'cash','completed'),(3,2,1,40,'upi','pending');
        UPDATE transactions SET booked_date='2026-12-20',created_at='2026-12-20 08:30',updated_at='2026-12-20 08:30'"""));wa.db.session.commit()
    def found(now):return [(ref,tokens) for _,ref,_,tokens in module.bills(1,now)]
    assert found(day.replace(hour=17))==[]  # food is still unpaid
    wa.db.session.execute(text("UPDATE transactions SET settlement_status='completed' WHERE id=3"));wa.db.session.commit()
    assert found(day.replace(hour=15,minute=30))==[]  # still playing the second hour
    assert found(day.replace(hour=17))==[(1,{'booking_id':'1','amount':'₹1,300.50','payment':'UPI + Cash','date and time':'Sun, 20 Dec, 2:00 PM to 4:00 PM'})]
    assert found(day.replace(hour=19))==[]  # too late, for example when a cafe turns bills on
    wa.db.session.execute(text("UPDATE transactions SET updated_at='2026-12-20 13:00' WHERE id=3"));wa.db.session.commit()
    assert len(found(day.replace(hour=19)))==1  # paid at 6:30 PM


def test_membership_pass_and_credit_messages(wa,monkeypatch):
    module=events(wa,monkeypatch,memberships=True,credit_dues=True)
    wa.db.session.execute(text("""INSERT INTO users VALUES(1,'Asha K'),(2,'Vik'),(3,'Ravi');
        INSERT INTO contact_info VALUES(1,'user','9876543211'),(2,'user','9876543212'),(3,'user','9876543213');
        INSERT INTO gamer_memberships(id,vendor_id,user_id,plan,starts_on,ends_on,price,created_at) VALUES
            (1,1,1,'{"name":"Pro"}',current_date,current_date+30,999,now()),
            (2,1,2,'{"name":"Basic"}',current_date-28,current_date+1,499,now()-interval '28 days'),
            (3,1,3,'{"name":"Basic"}',current_date-28,current_date+1,499,now()-interval '28 days'),
            (4,1,3,'{"name":"Basic"}',current_date+2,current_date+32,499,now()-interval '1 day');
        INSERT INTO cafe_passes VALUES(1,1,'Day Pass',200);
        INSERT INTO user_passes VALUES(1,2,1,now() AT TIME ZONE 'UTC',true,current_date,current_date+1);
        INSERT INTO monthly_credit_accounts VALUES(1,1,1,500,true,'Asha','9876543299',NULL),(2,1,2,0,true,NULL,NULL,NULL);
        INSERT INTO monthly_credit_ledgers VALUES(1,1,'charge',700,(now() AT TIME ZONE 'Asia/Kolkata')::date),(2,1,'payment',200,NULL),(3,2,'charge',50,(now() AT TIME ZONE 'Asia/Kolkata')::date)"""));wa.db.session.commit()
    module.automate_events();module.automate_events()
    rows=outbox(wa)
    assert [(t,p[1],p[2]) for t,p in rows]==[('hash_credit_payment_due_v2','Asha','₹500'),('hash_membership_active_v2','Asha','Pro'),
        ('hash_membership_active_v2','Vik','Day Pass'),('hash_membership_expiring_v2','Vik','Basic')]
    assert all(p[0]=='Cafe One' for _,p in rows) and balance(wa)==96


def test_broken_event_source_does_not_stop_the_others(wa,monkeypatch):
    module=events(wa,monkeypatch,memberships=True,cancellations=True)
    add_booking(wa,1,'Alex','9876543210')
    wa.db.session.execute(text("DROP TABLE user_passes;UPDATE bookings SET status='cancelled',updated_at=now()"));wa.db.session.commit()
    monkeypatch.setattr(module,'SOURCES',{k:module.SOURCES[k] for k in ('memberships','cancellations')})
    module.automate_events()
    assert [t for t,_ in outbox(wa)]==['hash_booking_cancelled_v2']


def test_every_message_opens_with_the_cafe_name():
    import re
    source=(ROOT/'services/whatsapp_catalog.py').read_text()
    import ast
    tree=next(n for n in ast.parse(source).body if isinstance(n,ast.Assign) and n.targets[0].id=='CATALOG')
    for item in tree.value.values:
        values={k.arg:ast.literal_eval(k.value) for k in item.keywords}
        body,fields=values['body'],values['fields']
        assert fields[0]=='cafe' and '{{1}}' in re.search(r'\*(.+?)\*',body.split('\n')[0]).group(1)
        assert not body.startswith('{{') and not body.rstrip('.!').endswith('}}') and len(body)<=1024
        assert sorted(set(re.findall(r'\{\{(\d+)\}\}',body)),key=int)==[str(i+1) for i in range(len([f for f in fields if f!='booking_path']))]
        assert values['category'] in ('UTILITY','MARKETING')


def test_earlier_design_keeps_sending_until_the_new_one_is_approved(wa,monkeypatch):
    import controllers.whatsapp_operations as operations
    from services import whatsapp_catalog as catalog
    wa.billing.save_config({'WABA_ID':'456','TEMPLATES':'[]'})
    old=[{'name':e['template'],'language':'en','status':'APPROVED'} for e in catalog.PREVIOUS.values()]
    state={'rows':old};created=[]
    monkeypatch.setattr(operations.requests,'get',lambda url,**kw:SimpleNamespace(ok=True,json=lambda:{'data':state['rows']}))
    monkeypatch.setattr(operations.requests,'post',lambda url,json=None,**kw:(created.append(json),SimpleNamespace(ok=True,status_code=200,json=lambda:{'status':'PENDING'}))[1])
    assert operations.refresh_catalog_statuses() and created==[]
    assert all(catalog.ready(k) for k in catalog.KINDS) and catalog.entry('confirmation')['template']=='hash_desk_booking_confirmed'
    wa.client.post('/api/admin/whatsapp/catalog/sync',headers={'x-admin-key':'admin-test-key'})
    assert len(created)==12 and all(c['name'].endswith('_v2') for c in created)
    button=next(c for c in created if c['name']=='hash_special_offer_v2')['components'][2]['buttons'][0]
    assert button['url']=='https://www.hashforgamers.com/book/{{1}}' and button['example']==['https://www.hashforgamers.com/book/your-cafe-1']
    # One new design is rejected, the rest are approved: only the rejected one stays on its earlier design.
    state['rows']=old+[{'name':e['template'],'language':'en','status':'REJECTED' if k=='update' else 'APPROVED','rejected_reason':'INCORRECT_CATEGORY'}
                       for k,e in catalog.CATALOG.items()]
    wa.client.post('/api/admin/whatsapp/catalog/sync',headers={'x-admin-key':'admin-test-key'})
    assert all(catalog.ready(k) for k in catalog.KINDS)
    assert catalog.entry('update')['template']=='hash_visit_update' and 'REJECTED (INCORRECT_CATEGORY)' in catalog.statuses()['update']['detail']
    assert catalog.entry('confirmation')['template']=='hash_desk_booking_confirmed_v2'
    assert catalog.components('hash_visit_update',['Cafe One','Alex','Hi'])==[dict(type='body',parameters=[dict(type='text',text=v) for v in ('Cafe One','Alex','Hi')])]


def test_saved_names_never_break_the_bold_text(wa):
    from services import whatsapp_catalog as catalog
    body=catalog.components('hash_visit_update',[' Hash *Gaming*  Cafe ','rahul','20% off *today*'])[0]['parameters']
    assert [p['text'] for p in body]==['Hash Gaming Cafe','Rahul','20% off *today*']
    assert '*Booking confirmed at Vortex*' in catalog.preview('confirmation','Vortex ')
    assert catalog.components('hfg_update',['Alex '])==[dict(type='body',parameters=[dict(type='text',text='Alex')])]


def test_admin_sets_the_price_and_size_of_a_pack(wa,monkeypatch):
    monkeypatch.setenv('SUPER_ADMIN_API_KEY','admin');admin={'x-admin-key':'admin'}
    status=lambda:wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json
    assert (status()['pack_price_paise'],status()['pack_size'])==(10000,100)
    for bad in ('0','-5','1.5','100001','many'):
        assert wa.client.put('/api/admin/whatsapp/config',json={'PACK_SIZE':bad},headers=admin).status_code==400
    saved=wa.client.put('/api/admin/whatsapp/config',json={'PACK_SIZE':'250','PACK_PRICE_PAISE':'19900'},headers=admin)
    assert saved.status_code==200 and saved.json['PACK_SIZE']=='250'
    assert (status()['pack_price_paise'],status()['pack_size'])==(19900,250)
    payment=dict(status='captured',order_id='order_250',currency='INR',amount=19900)
    gateway=SimpleNamespace(order=SimpleNamespace(create=lambda _:{'id':'order_250'}),payment=SimpleNamespace(fetch=lambda _:payment),
        utility=SimpleNamespace(verify_payment_signature=lambda _:True))
    monkeypatch.setattr(wa.payments,'gateway',lambda:(gateway,'key'))
    order=wa.client.post('/api/vendor/1/whatsapp/orders',json={'idempotency_key':str(uuid.uuid4())},headers=wa.headers).json
    assert (order['amount'],order['credits'])==(19900,250)
    # Changing the pack while a cafe is paying never changes what that cafe bought.
    wa.client.put('/api/admin/whatsapp/config',json={'PACK_SIZE':'50'},headers=admin)
    proof=dict(razorpay_order_id='order_250',razorpay_payment_id='pay_250',razorpay_signature='ok')
    verify=lambda:wa.client.post('/api/vendor/1/whatsapp/payments/verify',json=proof,headers=wa.headers).json['credits_added']
    assert verify()==250 and verify()==0
    assert balance(wa)==250


def test_admin_sees_and_adds_cafe_credits(wa):
    url='/api/admin/cafes/1/whatsapp-credits';admin={'x-admin-key':'admin-test-key'}
    assert wa.client.get(url).status_code==401 and wa.client.post(url,json={'credits':5}).status_code==401
    empty=wa.client.get(url,headers=admin).json
    assert (empty['credits'],empty['pack_size'],empty['top_ups'])==(0,100,[])
    add=lambda n,key=None,to=url:wa.client.post(to,json={'credits':n,'idempotency_key':key or str(uuid.uuid4()),'actor':'Asha'},headers=admin)
    for bad in (0,-5,1.5,'50',True,None,10001):assert add(bad).status_code==400
    assert add(5,'not-a-uuid').status_code==400
    assert add(5,to='/api/admin/cafes/99/whatsapp-credits').json['code']=='not_found'
    assert wa.client.get('/api/admin/cafes/99/whatsapp-credits',headers=admin).status_code==404
    key=str(uuid.uuid4())
    assert (add(250,key).json['credits'],add(250,key).json['credits'],balance(wa))==(250,250,250)
    # The same key for another cafe is that cafe's own top-up.
    assert add(40,key,'/api/admin/cafes/2/whatsapp-credits').json['credits']==40 and balance(wa)==250
    wa.billing.credit(1,-1,'send:x');wa.billing.credit(1,1,'refund:x');wa.billing.credit(1,30,'plan:7:20261201:30');wa.billing.credit(1,100,'purchase:'+str(uuid.uuid4()));wa.db.session.commit()
    body=wa.client.get(url,headers=admin).json
    assert body['credits']==380 and [(t['credits'],t['source']) for t in body['top_ups']]==[(100,'purchase'),(30,'plan'),(250,'admin')]
    # The cafe sees it as messages added, and it never counts as money collected.
    assert wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json['ledger'][-1]['reference'].startswith('purchase:')
    assert wa.client.get('/api/admin/whatsapp/operations',headers=admin).json['purchases']['packs']==0


def test_pack_size_needs_its_migration(wa):
    wa.db.session.execute(text('ALTER TABLE whatsapp_purchases DROP CONSTRAINT whatsapp_purchases_credits_check; ALTER TABLE whatsapp_purchases ADD CONSTRAINT whatsapp_purchases_credits_check CHECK(credits=100)'));wa.db.session.commit()
    with pytest.raises(ValueError,match='20261226_whatsapp_pack_size'):wa.billing.save_config({'PACK_SIZE':'250'})
    wa.billing.save_config({'PACK_SIZE':'100','PACK_PRICE_PAISE':'5000'})


@pytest.fixture
def plans(wa):
    """Cafe plans as the dashboard service saves them; returns save() and run()."""
    wa.db.session.execute(text('CREATE TABLE subscriptions(id serial primary key,vendor_id integer,status text,current_period_start timestamptz,current_period_end timestamptz,commercial_terms json)'));wa.db.session.commit()
    module=importlib.import_module('services.whatsapp_plan_messages');module=importlib.reload(module)
    now=datetime.now(timezone.utc)
    def save(messages,start=-1,end=29,paid=None,anchor=None,status='active'):
        day=lambda n:now+timedelta(days=n)
        terms=None if messages is None else dict(whatsapp_messages=messages,cycle_start=day(start if anchor is None else anchor).isoformat())
        if paid is not None:terms['paid_through']=day(paid).isoformat()
        wa.db.session.execute(text("UPDATE subscriptions SET status='expired' WHERE vendor_id=1"))
        wa.db.session.execute(text('INSERT INTO subscriptions(vendor_id,status,current_period_start,current_period_end,commercial_terms) VALUES(1,:s,:a,:b,CAST(:t AS json))'),dict(s=status,a=day(start),b=day(end),t=json.dumps(terms) if terms else None));wa.db.session.commit()
    def run():
        module.grant_plan_messages();module.grant_plan_messages()
        return balance(wa)
    return SimpleNamespace(save=save,run=run,module=module)


def test_plan_messages_arrive_once_a_month(wa,plans):
    plans.save(300,start=-1,end=364)
    assert plans.run()==300
    assert wa.db.session.execute(text('SELECT count(*) FROM whatsapp_cafe_settings WHERE vendor_id=1')).scalar()==1
    # A month later the next set is added on top of what is left.
    wa.db.session.execute(text("UPDATE whatsapp_credit_ledger SET created_at=created_at-interval '32 days'"));wa.db.session.commit()
    assert plans.run()==300  # same plan month and reference: a clock change cannot add twice
    wa.db.session.execute(text("UPDATE subscriptions SET commercial_terms=json_build_object('whatsapp_messages',300,'cycle_start',now()-interval '33 days')"));wa.db.session.commit()
    assert plans.run()==600


def test_upgrade_adds_only_the_difference(wa,plans):
    plans.save(100,start=-10,end=20);assert plans.run()==100
    plans.save(300,start=0,end=20,anchor=-10);assert plans.run()==300
    plans.save(100,start=0,end=20,anchor=-10);assert plans.run()==300


def test_plan_messages_need_a_paid_plan(wa,plans):
    for args in (dict(messages=None),dict(messages=0),dict(messages=100,status='expired'),dict(messages=100,start=-40,end=-1),dict(messages=100,start=-32,end=2,paid=-1)):
        plans.save(**args);assert plans.run()==0,args
    # Renewed early: the saved cycle starts in the future.
    plans.save(100,start=-20,end=40,paid=40,anchor=10);assert plans.run()==100


def test_plan_months_follow_short_months(plans):
    at=lambda *a:datetime(*a,tzinfo=timezone.utc)
    assert plans.module.month_start(at(2027,1,31,9),at(2027,2,28,8))==at(2027,1,31,9)
    assert plans.module.month_start(at(2027,1,31,9),at(2027,2,28,9))==at(2027,2,28,9)
    assert plans.module.month_start(at(2027,1,31,9),at(2027,3,30))==at(2027,2,28,9)
    assert plans.module.month_start(at(2026,12,5),at(2027,1,4))==at(2026,12,5)


def test_number_labels_and_stop_start(wa,monkeypatch):
    def hook(value):
        value['metadata']={'phone_number_id':'123'}
        raw=json.dumps({'entry':[{'changes':[{'value':value}]}]}).encode()
        sig='sha256='+hmac.new(b'app-secret',raw,hashlib.sha256).hexdigest()
        assert wa.client.post('/api/whatsapp/webhook',data=raw,headers={'X-Hub-Signature-256':sig,'Content-Type':'application/json'}).status_code==200
    say=lambda body:hook({'messages':[{'from':'919876543210','text':{'body':body}}]})
    phones=['98765 43210','+919876543211','12345']
    def labels():
        response=wa.client.post('/api/vendor/1/whatsapp/numbers',json={'phones':phones},headers=wa.headers)
        assert response.status_code==200,response.json
        return [response.json['numbers'][p] for p in phones]
    assert labels()==['unknown','unknown','invalid']
    for number,pid in (('919876543210','a'),('919876543211','b')):
        wa.db.session.execute(text("INSERT INTO whatsapp_outbox(id,vendor_id,recipient,template,language,parameters,consent_note,actor,status,provider_id,purpose) VALUES(:id,1,:p,'t','en','[]','n','owner','sent',:pid,'promotions')"),dict(id=str(uuid.uuid4()),p=number,pid=pid))
    wa.db.session.commit()
    hook({'statuses':[{'id':'a','status':'delivered','recipient_id':'919876543210'},{'id':'b','status':'failed','recipient_id':'919876543211','errors':[{'code':131026}]}]})
    assert labels()==['valid','unreachable','invalid']
    say('dont stop');say('What is the start time?');assert labels()[0]=='valid'
    say('STOP.');assert labels()[0]=='stopped'
    say('Start');assert labels()[0]=='valid'
    # Offers switched off inside WhatsApp count as stopped too.
    wa.db.session.execute(text("UPDATE whatsapp_outbox SET status='sent',provider_id='c' WHERE provider_id='a'"));wa.db.session.commit()
    hook({'statuses':[{'id':'c','status':'failed','recipient_id':'919876543210','errors':[{'code':131050}]}]})
    assert labels()[0]=='stopped'
    wa.db.session.execute(text("UPDATE whatsapp_outbox SET status='sent' WHERE provider_id='b'"));wa.db.session.commit()
    hook({'statuses':[{'id':'b','status':'delivered','recipient_id':'919876543211'}]})
    assert labels()[1]=='valid'
    assert wa.client.post('/api/vendor/1/whatsapp/numbers',json={'phones':'x'},headers=wa.headers).status_code==400


def test_staff_can_switch_whatsapp_off_for_one_booking(wa,monkeypatch):
    from services.whatsapp_automation import automate_bookings
    sync_all_approved(wa,monkeypatch)
    wa.db.session.execute(text(BOOKING_TABLES));wa.db.session.commit()
    can_confirm=lambda:wa.client.post('/api/vendor/1/whatsapp/numbers',json={'phones':[]},headers=wa.headers).json['confirmations']
    assert can_confirm() is False  # no messages left
    fund(wa);assert can_confirm() is True
    for booking in (1,2):add_booking(wa,booking,'Alex',f'987654321{booking}')
    wa.db.session.execute(text("""UPDATE whatsapp_cafe_settings SET enabled_since=now()-interval '1 day';
        UPDATE bookings SET squad_details='{"enabled": false, "whatsapp_off": true}' WHERE id=2"""));wa.db.session.commit()
    automate_bookings()
    assert {r[0] for r in wa.db.session.execute(text('SELECT recipient FROM whatsapp_outbox'))}=={'919876543211'}
    wa.client.put('/api/vendor/1/whatsapp/preferences',json={'confirmations':False},headers=wa.headers)
    assert can_confirm() is False


def test_cafe_chooses_where_the_desk_switch_starts(wa):
    start=lambda:wa.client.post('/api/vendor/1/whatsapp/numbers',json={'phones':[]},headers=wa.headers).json['confirmation_default']
    save=lambda value:wa.client.put('/api/vendor/1/whatsapp/preferences',json={'desk_confirmation_default':value},headers=wa.headers)
    assert start() is True
    assert save('no').status_code==400 and start() is True
    assert save(False).status_code==200 and start() is False
    prefs=wa.client.get('/api/vendor/1/whatsapp/preferences',headers=wa.headers).json
    assert prefs['confirmations'] is True and prefs['desk_confirmation_default'] is False


def test_activity_shows_the_number_and_the_message(wa):
    import jwt
    from services.whatsapp_catalog import CATALOG
    def save(template,values):
        wa.db.session.execute(text("""INSERT INTO whatsapp_outbox(id,vendor_id,recipient,template,language,parameters,consent_note,actor,purpose)
            VALUES(:id,1,'919876543210',:t,'en',CAST(:p AS jsonb),'test','automation','confirmations')"""),
            dict(id=str(uuid.uuid4()),t=template,p=json.dumps(values)));wa.db.session.commit()
    save(CATALOG['confirmation']['template'],['Cafe One','rahul','Sat, 2 Jan','7:30 PM','PC','10234','cafe-one-1'])
    row=wa.client.get('/api/vendor/1/whatsapp',headers=wa.headers).json['messages'][0]
    assert row['phone']=='+919876543210' and row['recipient']=='••••3210' and row['customer']=='Rahul'
    assert row['summary']=='Sat, 2 Jan · 7:30 PM · PC · Booking ID 10234'
    assert row['text'].startswith('✅ *Booking confirmed at Cafe One*') and 'Hi Rahul' in row['text'] and '{{' not in row['text']
    assert row['button']=='View cafe & directions' and 'cafe-one-1' not in row['text']
    demo={**wa.headers,'Authorization':'Bearer '+jwt.encode({'demo':True},'x'*32,algorithm='HS256')}
    row=wa.client.get('/api/vendor/1/whatsapp',headers=demo).json['messages'][0]
    assert row['phone'] is None and row['recipient']=='••••3210'


def test_sent_message_handles_notes_and_unknown_templates():
    sys.path.insert(0,str(ROOT))
    from services.whatsapp_catalog import sent_message
    row=sent_message('hash_visit_update_v2',['Cafe One','Gamer','We open at 5 {{1}}'])
    assert 'We open at 5 {{1}}' in row['text'] and row['customer'] is None and row['summary']=='We open at 5 {{1}}'
    assert sent_message('hfg_update',['Alex'])['text'] is None
    assert sent_message('hash_visit_update_v2',['only one'])['text'] is None
    assert sent_message('hash_visit_update_v2',None)['text'] is None
