"""Run with DESK_TEST_URI pointing at a disposable PostgreSQL database."""
import importlib.util
import os
import sys
import types
import uuid
from pathlib import Path
from datetime import time
import pytest
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture
def env(monkeypatch):
    uri=os.getenv('DESK_TEST_URI')
    if not uri:
        pytest.skip('DESK_TEST_URI is required for isolated PostgreSQL integration tests')
    schema='desk_test_'+uuid.uuid4().hex
    app=Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=uri,SQLALCHEMY_ENGINE_OPTIONS={'connect_args':{'options':f'-csearch_path={schema}'}})
    db=SQLAlchemy(app)
    monkeypatch.delitem(sys.modules, 'services.desk_consoles', raising=False)
    services=types.ModuleType('services');services.__path__=[str(ROOT/'services')];monkeypatch.setitem(sys.modules,'services',services)
    ext=types.ModuleType('db.extensions');ext.db=db;monkeypatch.setitem(sys.modules,'db.extensions',ext)
    access=types.ModuleType('services.vendor_access');access.require_vendor_permission=lambda *args:lambda f:f;monkeypatch.setitem(sys.modules,access.__name__,access)
    spec=importlib.util.spec_from_file_location('tested_desk_operations',ROOT/'controllers/desk_operations.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);app.register_blueprint(module.desk,url_prefix='/api')
    with app.app_context():
        db.session.execute(text(f'CREATE SCHEMA {schema}'))
        db.session.execute(text('CREATE TABLE vendors(id integer primary key); CREATE TABLE available_games(id integer primary key,vendor_id integer); CREATE TABLE cafe_passes(id integer); INSERT INTO vendors VALUES(1),(2); INSERT INTO available_games VALUES(1,1),(2,2)'))
        db.session.commit()
        for filename in ['20261103_desk_rates_and_history.sql','20261108_unified_pricing.sql','20261109_custom_desk_pricing.sql','20261109_custom_desk_pricing.sql']:
            db.session.execute(text((ROOT/'sql'/filename).read_text()));db.session.commit()
        db.session.execute(text("""CREATE TABLE consoles(id integer primary key,vendor_id integer,model_number text);
          CREATE TABLE available_game_console(available_game_id integer,console_id integer);
          CREATE TABLE hardware_specifications(console_id integer,screen_size_inches integer);
          CREATE TABLE maintenance_status(console_id integer,available_status text);
          CREATE TABLE bookings(id integer primary key,squad_details jsonb);
          CREATE TABLE vendor_1_dashboard(book_id integer,console_id integer,book_status text,date date,start_time time,end_time time);
          CREATE TABLE cafe_play_sessions(console_claim integer,ends_at timestamp,booking_end timestamp,deadline timestamp,minutes integer,started_at timestamp,created_at timestamp);
          INSERT INTO consoles VALUES(11,1,'PS 55'),(12,1,'PS 77'),(13,2,'Other cafe'),(14,1,'PS 77 B');
          INSERT INTO available_game_console VALUES(1,11),(1,12),(2,13),(1,14);
          INSERT INTO hardware_specifications VALUES(11,55),(12,77),(13,77),(14,77);
        """));db.session.commit()
        db.session.execute(text((ROOT/'sql/20261110_desk_console_assignment.sql').read_text()));db.session.commit()
        yield types.SimpleNamespace(client=app.test_client(),db=db,module=module)
        db.session.rollback();db.session.execute(text(f'DROP SCHEMA {schema} CASCADE'));db.session.commit();db.session.remove();db.engine.dispose()

def card():
    return dict(game_id=1,profile='custom_example',definition=dict(name='Premium',model_name='Weekend group',screen_size_inches=77,game_variant='',controllers_included=True,rules=[dict(min_minutes=1,max_minutes=None,min_players=1,max_players=8,amount='99.50',unit_minutes=45,per_player=True)]))

def test_custom_pricing_lifecycle_and_scope(env):
    e=env;url='/api/vendor/1/desk-rates'
    data=card();assert e.client.put(url,json=data).status_code==200
    saved=e.client.get(url).json[0]
    assert saved['definition']['screen_size_inches']==77 and saved['pricing_mode']=='variants'
    slots=[types.SimpleNamespace(id=1,start_time=time(10),end_time=time(10,30)),types.SimpleNamespace(id=2,start_time=time(10,30),end_time=time(11,30))]
    assert sum(e.module.desk_slot_prices(1,1,data['profile'],6,slots,revision=1).values())==1194
    assert e.client.put('/api/vendor/2/desk-rates',json=data).status_code==400
    assert e.client.get('/api/vendor/2/desk-rates').json==[]
    data['revision']=1;data['definition']['rules'][0]['amount']='100'
    assert e.client.put(url,json=data).status_code==200
    assert e.client.put(url,json=data).status_code==409
    with pytest.raises(ValueError):e.module.desk_slot_prices(1,1,data['profile'],6,slots,revision=1)
    assert e.client.patch(url,json=dict(game_id=1,profile=data['profile'],revision=2,archived=True)).status_code==200
    with pytest.raises(ValueError):e.module.desk_slot_prices(1,1,data['profile'],6,slots)
    assert e.client.patch(url,json=dict(game_id=1,profile=data['profile'],revision=3,archived=False)).status_code==200
    restored=e.client.get(url).json[0];assert not restored['archived'] and not restored['is_active']
    assert e.client.patch(url,json=dict(game_id=1,profile=data['profile'],revision=4,is_active=True)).status_code==200
    assert sum(e.module.desk_slot_prices(1,1,data['profile'],6,slots,revision=5).values())==1200
    assert e.client.put(url+'/mode',json=dict(game_id=1,mode='slot')).status_code==200
    saved=e.client.get(url).json[0];assert saved['is_active'] and saved['pricing_mode']=='slot'
    with pytest.raises(ValueError):e.module.desk_slot_prices(1,1,data['profile'],6,slots)
    assert e.client.put(url+'/mode',json=dict(game_id=1,mode='variants')).status_code==200
    assert sum(e.module.desk_slot_prices(1,1,data['profile'],6,slots).values())==1200


def test_ambiguous_rules_never_persist(env):
    data=card();data['definition']['rules']*=2
    result=env.client.put('/api/vendor/1/desk-rates',json=data)
    assert result.status_code==400 and 'overlap' in result.json['error']
    assert env.client.get('/api/vendor/1/desk-rates').json==[]


def test_console_mapping_scope_screen_and_reservation(env):
    from services.desk_consoles import reserve, windows
    from datetime import date
    data=card();data['definition']['console_ids']=[11]
    assert env.client.put('/api/vendor/1/desk-rates',json=data).status_code==400
    data['definition']['console_ids']=[13]
    assert env.client.put('/api/vendor/1/desk-rates',json=data).status_code==400
    data['definition']['console_ids']=[12,14]
    assert env.client.put('/api/vendor/1/desk-rates',json=data).status_code==200
    spans=windows(date(2030,1,1),[types.SimpleNamespace(start_time=time(23),end_time=time(1))])
    assert reserve(1,1,data['definition'],spans,1,[12])==[12]
    env.db.session.execute(text("INSERT INTO bookings VALUES(1,'{\"desk_console_ids\":[12],\"assigned_console_ids\":[12]}'); INSERT INTO vendor_1_dashboard VALUES(1,12,'upcoming','2030-01-01','23:00','01:00')"));env.db.session.commit()
    with pytest.raises(ValueError):reserve(1,1,data['definition'],spans,1,[12])
    assert reserve(1,1,data['definition'],spans,1)==[14]
    env.db.session.execute(text("UPDATE vendor_1_dashboard SET book_status='cancelled' WHERE book_id=1"));env.db.session.commit()
    assert reserve(1,1,data['definition'],spans,1,[12])==[12]
    env.db.session.rollback()


def test_assignment_guard_blocks_wrong_console_and_other_bookings(env):
    from sqlalchemy.exc import IntegrityError
    env.db.session.execute(text("INSERT INTO bookings VALUES(1,'{\"desk_console_ids\":[12]}'),(2,'{}'); INSERT INTO vendor_1_dashboard VALUES(1,12,'upcoming','2030-01-01','10:00','11:00')"));env.db.session.commit()
    with pytest.raises(IntegrityError):
        env.db.session.execute(text("UPDATE vendor_1_dashboard SET console_id=11,book_status='current' WHERE book_id=1"))
    env.db.session.rollback()
    with pytest.raises(IntegrityError):
        env.db.session.execute(text("INSERT INTO vendor_1_dashboard VALUES(2,12,'current','2030-01-01','10:30','11:30')"))
    env.db.session.rollback()
    env.db.session.execute(text("UPDATE vendor_1_dashboard SET book_status='current' WHERE book_id=1"));env.db.session.commit()


def test_special_game_rate_preserves_standard_pricing_and_enforces_scope(env):
    e = env
    normal = card()
    assert e.client.put('/api/vendor/1/desk-rates',json=normal).status_code == 200
    premium = card()
    premium['profile'] = 'gta6'
    premium['definition']['game_variant'] = 'GTA 6'
    premium['definition']['rules'][0]['amount'] = '250'
    assert e.client.put('/api/vendor/1/desk-rates',json=premium).status_code == 200
    slots = [types.SimpleNamespace(id=1,start_time=time(10),end_time=time(11))]
    with pytest.raises(ValueError, match='match this game'):
        e.module.desk_slot_prices(1,1,normal['profile'],1,slots,pricing_game='GTA6')
    with pytest.raises(ValueError, match='match this game'):
        e.module.desk_slot_prices(1,1,'gta6',1,slots,pricing_game='')
    assert sum(e.module.desk_slot_prices(1,1,'gta6',1,slots,pricing_game='GTA6').values()) == 333.33
    assert sum(e.module.desk_slot_prices(1,1,normal['profile'],1,slots,pricing_game='').values()) == 132.67


def test_special_only_card_does_not_enable_variants_for_other_games(env):
    e = env
    special = card()
    special['definition']['game_variant'] = 'GTA 6'
    assert e.client.put('/api/vendor/1/desk-rates',json=special).status_code == 200
    assert e.client.get('/api/vendor/1/desk-rates').json[0]['pricing_mode'] == 'slot'
    assert e.client.put('/api/vendor/1/desk-rates/mode',json={'game_id':1,'mode':'variants'}).status_code == 400
    assert e.client.patch('/api/vendor/1/desk-rates',json={'game_id':1,'profile':special['profile'],'revision':1,'is_active':True}).status_code == 200
    assert e.client.get('/api/vendor/1/desk-rates').json[0]['pricing_mode'] == 'slot'
    slots = [types.SimpleNamespace(id=1,start_time=time(10),end_time=time(11))]
    assert sum(e.module.desk_slot_prices(1,1,special['profile'],1,slots,pricing_game='GTA6').values()) == 132.67


def test_public_customer_rates_are_scoped_and_do_not_expose_staff_data(env):
    e = env
    e.db.session.execute(text("ALTER TABLE available_games ADD COLUMN game_name text, ADD COLUMN single_slot_price numeric; UPDATE available_games SET game_name='PlayStation',single_slot_price=50"))
    e.db.session.commit()
    standard = card()
    assert e.client.put('/api/vendor/1/desk-rates', json=standard).status_code == 200
    premium = card()
    premium['profile'] = 'gta6'
    premium['definition']['game_variant'] = 'GTA 6'
    premium['definition']['console_ids'] = [12]
    assert e.client.put('/api/vendor/1/desk-rates', json=premium).status_code == 200
    response = e.client.get('/api/games/vendor/1/pricing')
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    body = response.json
    assert body['app_game_specific_booking_supported'] is False
    platform = body['platforms'][0]
    assert platform['standard']['base_slot_price'] == '50.00'
    assert len(platform['standard']['rate_cards']) == 1
    assert platform['game_specific'][0]['game_variant'] == 'GTA 6'
    assert 'console_ids' not in platform['game_specific'][0]
    assert platform['game_specific'][0]['booking_channels'] == ['dashboard']
    assert e.client.get('/api/games/vendor/2/pricing').json['platforms'][0]['game_specific'] == []
    assert e.client.get('/api/games/vendor/999/pricing').json['platforms'] == []
    assert e.client.put('/api/vendor/1/desk-rates/mode', json={'game_id':1,'mode':'slot'}).status_code == 200
    platform = e.client.get('/api/games/vendor/1/pricing').json['platforms'][0]
    assert platform['standard']['rate_cards'] == []
    assert len(platform['game_specific']) == 1
    assert e.client.patch('/api/vendor/1/desk-rates', json={'game_id':1,'profile':'gta6','revision':1,'archived':True}).status_code == 200
    assert e.client.get('/api/games/vendor/1/pricing').json['platforms'][0]['game_specific'] == []


def test_live_slot_capacity_limits_overdue_holds_even_after_midnight(env, monkeypatch):
    from datetime import date, datetime
    monkeypatch.delitem(sys.modules, 'services.live_slot_capacity', raising=False)
    from services.live_slot_capacity import load_console_holds, free_console_capacity
    now = datetime(2030, 1, 2, 12, 10)
    e = env
    # Three physical consoles, including a squad console, still held from yesterday.
    e.db.session.execute(text("""INSERT INTO bookings VALUES
        (10,'{"assigned_console_ids":[14]}'),(11,'{}');
        INSERT INTO vendor_1_dashboard VALUES
        (10,11,'current','2030-01-01','20:00','21:00'),
        (11,12,'current','2030-01-01','23:00','01:00');"""))
    e.db.session.commit()
    holds = load_console_holds(1, [1])
    assert free_console_capacity(holds, 1, date(2030,1,2), time(12), time(12,30), now=now) == 0
    # A duplicate dashboard row does not consume a fourth console.
    e.db.session.execute(text("INSERT INTO vendor_1_dashboard VALUES (11,12,'current','2030-01-01','23:00','01:00')"))
    e.db.session.commit()
    assert free_console_capacity(load_console_holds(1,[1]),1,'2030-01-02',time(12),time(12,30),now=now) == 0
    e.db.session.execute(text("UPDATE vendor_1_dashboard SET book_status='completed' WHERE book_id=11"))
    e.db.session.commit()
    assert free_console_capacity(load_console_holds(1,[1]),1,'2030-01-02',time(12),time(12,30),now=now) == 1
    e.db.session.execute(text("CREATE TABLE vendor_2_dashboard (LIKE vendor_1_dashboard)"))
    e.db.session.commit()
    assert load_console_holds(2,[1]) == {}
    # Future reservations only block their actual interval, including overnight.
    e.db.session.execute(text("UPDATE vendor_1_dashboard SET book_status='completed'; INSERT INTO vendor_1_dashboard VALUES (11,12,'upcoming','2030-01-02','23:00','01:00')"))
    e.db.session.commit()
    holds = load_console_holds(1,[1])
    assert free_console_capacity(holds,1,'2030-01-03',time(0),time(0,30)) == 2
    assert free_console_capacity(holds,1,'2030-01-03',time(1),time(1,30)) == 3


def test_extension_keeps_own_console_and_names_the_next_booking(env):
    """Extend on a rate-card cafe: the player's own running booking (and its chain) is not
    a conflict; another player's later booking caps it with a clear time."""
    from services.desk_consoles import available, reserve, windows, chain_ids
    from datetime import date, datetime
    data=card();data['definition']['console_ids']=[12,14]
    assert env.client.put('/api/vendor/1/desk-rates',json=data).status_code==200
    db=env.db
    db.session.execute(text("ALTER TABLE vendor_1_dashboard ADD COLUMN user_id integer"))
    db.session.execute(text("""INSERT INTO bookings VALUES(1,'{"assigned_console_ids":[12]}'),(2,'{"assigned_console_ids":[12]}'),(3,'{"assigned_console_ids":[12]}');
      INSERT INTO vendor_1_dashboard VALUES(1,12,'current','2030-01-01','20:00','21:00',7),
        (2,12,'current','2030-01-01','21:00','21:30',7),(3,12,'upcoming','2030-01-01','22:15','23:00',8)"""));db.session.commit()
    # Before the fix: any 'current' row on the console was a conflict, so the extension failed.
    span=[(datetime(2030,1,1,21,30),datetime(2030,1,1,22,0))]
    assert [r['id'] for r in available(1,1,data['definition'],span)]==[14]
    skip=chain_ids(1,2)
    assert skip==[1,2]  # its chain, never the other player's booking
    assert reserve(1,1,data['definition'],span,1,[12],exclude_booking_ids=skip)==[12]
    # A QR/kiosk claim made for the same booking is the player's own session too.
    db.session.execute(text("ALTER TABLE cafe_play_sessions ADD COLUMN booking_ids json"))
    db.session.execute(text("""INSERT INTO cafe_play_sessions(console_claim,started_at,ends_at,booking_ids)
      VALUES(12,'2030-01-01 14:30','2030-01-01 16:30','[2]')"""))
    assert reserve(1,1,data['definition'],span,1,[12],exclude_booking_ids=skip)==[12]
    assert [r['id'] for r in available(1,1,data['definition'],span,exclude_booking_ids=[1])]==[14]
    long=[(datetime(2030,1,1,21,30),datetime(2030,1,1,22,30))]
    with pytest.raises(ValueError, match='booked by another player from 10:15 PM'):
        reserve(1,1,data['definition'],long,1,[12],exclude_booking_ids=skip)
    # Without an extension the old generic message is unchanged.
    with pytest.raises(ValueError, match='unavailable or incompatible'):
        reserve(1,1,data['definition'],long,1,[12])
    db.session.rollback()
