import importlib.util
from pathlib import Path
from datetime import date
from types import SimpleNamespace
import pytest
spec=importlib.util.spec_from_file_location('credit_workflow',Path(__file__).resolve().parents[1]/'services/credit_workflow.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
@pytest.mark.parametrize('value',['NaN','Infinity',-1,True,'1.001','abc'])
def test_invalid_money_rejected(value):
    with pytest.raises(ValueError):module.amount(value)

def test_limits_and_sensitive_field_validation():
    valid=dict(credit_limit=500,billing_cycle_day=1,grace_days=0,is_active=True,email='player@example.com')
    assert module.validate_account(valid,159)==(500,1,0)
    for changes in [dict(credit_limit=100),dict(billing_cycle_day=29),dict(grace_days=-1),dict(is_active='yes'),dict(email='invalid'),dict(id_proof_number='x'*101),dict(phone_number='letters')]:
        with pytest.raises(ValueError):module.validate_account({**valid,**changes},159)

def test_contact_fields_must_be_real():
    valid=dict(credit_limit=500,billing_cycle_day=1,grace_days=0,is_active=True)
    body={**valid,'phone_number':'+91 98123 45678','whatsapp_number':'098123 45678','customer_name':'  Aarav   Mehta ','email':' A@B.IN '}
    module.validate_account(body,0)
    assert (body['phone_number'],body['whatsapp_number'],body['customer_name'],body['email'])==('9812345678','9812345678','Aarav Mehta','a@b.in')
    for changes in [dict(phone_number='98547586558998555'),dict(phone_number='9999999999'),dict(whatsapp_number='12345'),
                    dict(customer_name='12345'),dict(customer_name='aaaaaaaa'),dict(pincode='0123'),dict(id_proof_number='x!'),
                    dict(credit_limit=1000001)]:
        with pytest.raises(ValueError):module.validate_account({**valid,**changes},0)

def test_due_is_distinct_from_total_outstanding():
    entries=[SimpleNamespace(entry_type='charge',amount=100,due_date=date(2030,1,1)),SimpleNamespace(entry_type='charge',amount=80,due_date=date(2030,2,1)),SimpleNamespace(entry_type='payment',amount=30,due_date=None)]
    assert module.amount_due(entries,150,date(2030,1,15))==70
    assert module.amount_due(entries,150,date(2030,2,15))==150
    assert module.amount_due(entries,50,date(2030,2,15))==50
    entries.append(SimpleNamespace(entry_type='adjustment',amount=-20,due_date=date(2030,1,15)))
    assert module.amount_due(entries,130,date(2030,1,15))==50

# Exercise production route validation without booting external services.
import ast
from flask import Flask, jsonify, request
from unittest.mock import Mock

def route(name,account):
    source=Path(__file__).resolve().parents[1]/'controllers/booking_controller.py'
    tree=ast.parse(source.read_text());fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name);fn.decorator_list=[]
    query=Mock();query.filter_by.return_value=query;query.with_for_update.return_value=query;query.first.return_value=account
    scope=dict(request=request,jsonify=jsonify,MonthlyCreditAccount=SimpleNamespace(query=query),db=SimpleNamespace(session=Mock()))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn],type_ignores=[])),str(source),'exec'),scope)
    return scope[name],scope

@pytest.mark.parametrize('body,message',[
    ({'user_id':1,'amount':20,'confirmed':True},'exceeds'),
    ({'user_id':1,'amount':'NaN','confirmed':True},'valid amount'),
    ({'user_id':1,'amount':5},'Confirm'),
    ({'user_id':1,'amount':5,'confirmed':True,'mode_of_payment':'Other'},'method'),
])
def test_payment_rejects_overpayment_invalid_money_and_missing_confirmation(body,message):
    app=Flask(__name__);fn,scope=route('settle_monthly_credit',SimpleNamespace(outstanding_amount=16))
    with app.test_request_context(json=body):
        response,status=fn(1)
        assert status==400 and message in response.json['message']
        scope['db'].session.add.assert_not_called()

@pytest.mark.parametrize('change,reason,confirmed',[(501,'Correction',True),(-17,'Correction',True),(1,'x',True),(1,'Correction',False)])
def test_adjustment_rejects_unsafe_balances_and_missing_reason(change,reason,confirmed):
    app=Flask(__name__);fn,scope=route('adjust_monthly_credit',SimpleNamespace(outstanding_amount=16,credit_limit=500))
    with app.test_request_context(json=dict(user_id=1,amount=change,reason=reason,confirmed=confirmed)):
        response,status=fn(1)
        assert status==400
        scope['db'].session.add.assert_not_called()


# Kid PC-session dues (posted by hfg-dashboard) are collected per session, never by month-end settle.
_kid_spec=importlib.util.spec_from_file_location('kid_session_credit_cap',Path(__file__).resolve().parents[1]/'services/kid_session_credit.py')

def _kid_module(monkeypatch):
    import sys,types
    db_mod=types.ModuleType('db');db_mod.__path__=[];ext=types.ModuleType('db.extensions');ext.db=SimpleNamespace(session=Mock())
    monkeypatch.setitem(sys.modules,'db',db_mod);monkeypatch.setitem(sys.modules,'db.extensions',ext)
    mod=importlib.util.module_from_spec(_kid_spec);_kid_spec.loader.exec_module(mod);return mod,ext.db

def test_settlement_cap_excludes_kid_session_dues(monkeypatch):
    mod,_=_kid_module(monkeypatch)
    assert mod.settlement_cap(500,120.5)==379.5
    assert mod.settlement_cap(100,150)==0
    assert mod.settlement_cap(None,0)==0

def test_open_kid_sessions_sums_open_amounts_and_survives_missing_table(monkeypatch):
    mod,db=_kid_module(monkeypatch)
    from contextlib import nullcontext
    db.session.begin_nested.return_value=nullcontext()
    rows=[dict(user_id=7,session_id='s1',station='PC 05',console_id=5,started_at=None,ended_at=None,charged_paise=6000,settled_paise=1000,reversed_paise=0,over_limit=True,created_at=None),
          dict(user_id=7,session_id='s2',station='PC 06',console_id=6,started_at=None,ended_at=None,charged_paise=2000,settled_paise=0,reversed_paise=2000,over_limit=False,created_at=None),
          dict(user_id=8,session_id='s3',station='PC 01',console_id=1,started_at=None,ended_at=None,charged_paise=1550,settled_paise=0,reversed_paise=0,over_limit=False,created_at=None)]
    db.session.execute.return_value.mappings.return_value.all.return_value=rows
    items=mod.open_kid_sessions(1)
    assert [(i['session_id'],i['open_amount']) for i in items]==[('s1',50.0),('s3',15.5)]
    assert mod.kid_due_by_user(1)=={7:50.0,8:15.5}
    db.session.execute.side_effect=Exception('relation "kid_session_credit_links" does not exist')
    assert mod.open_kid_sessions(1)==[] and mod.kid_due_by_user(1)=={}
