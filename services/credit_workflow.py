"""Validation and balance labels shared by the credit management workflow."""
from decimal import Decimal, InvalidOperation
from datetime import date
import re

def amount(value, *, positive=False, signed=False):
    try:
        if isinstance(value,bool):raise ValueError()
        result=Decimal(str(value))
        if not result.is_finite() or abs(result)>99999999 or result!=result.quantize(Decimal('.01')) or (not signed and result<0) or (positive and result<=0):raise ValueError()
        return float(result)
    except (InvalidOperation,ValueError,TypeError):raise ValueError('Enter a valid amount with up to two decimal places.')

SENSITIVE=('address_line1','address_line2','city','state','pincode','id_proof_type','id_proof_number')

# Same rules as hash-dashboard lib/validation.ts (one desk credit limit is at most ₹10,00,000).
MAX_CREDIT_LIMIT=1000000
_FILLER_PHONES={'1234567890','9876543210','0123456789'}

def indian_mobile(value):
    """10-digit Indian mobile (+91 / 91 / 0 in front allowed) as 10 digits; ValueError otherwise."""
    raw=str(value or '').strip()
    digits=re.sub(r'\D','',raw)
    if re.fullmatch(r'[+\d\s()-]+',raw):
        if len(digits)==12 and digits.startswith('91'):digits=digits[2:]
        elif len(digits)==11 and digits.startswith('0'):digits=digits[1:]
        if re.fullmatch(r'[6-9]\d{9}',digits) and not re.fullmatch(r'(\d)\1+',digits) and digits not in _FILLER_PHONES:return digits
    raise ValueError('Enter a valid 10-digit Indian mobile number.')

def person_name(value,label='Player name',maximum=80):
    name=' '.join(str(value or '').split())
    if not 2<=len(name)<=maximum or not any(ch.isalpha() for ch in name) or re.search(r'[\x00-\x1f<>]',name) or re.search(r'(.)\1{5,}',name):
        raise ValueError(f'{label} must be 2-{maximum} characters and contain letters.')
    return name

def validate_account(body, outstanding=0):
    limit=amount(body['credit_limit'])
    if limit>MAX_CREDIT_LIMIT:raise ValueError('Credit limit must be at most ₹10,00,000.')
    if limit<outstanding:raise ValueError('Credit limit cannot be lower than the outstanding balance. Record a payment or adjustment first.')
    day=body.get('billing_cycle_day',1);grace=body.get('grace_days',5)
    if type(day) is not int or not 1<=day<=28:raise ValueError('Billing day must be from 1 to 28.')
    if type(grace) is not int or not 0<=grace<=90:raise ValueError('Grace period must be from 0 to 90 days.')
    if type(body.get('is_active',True)) is not bool:raise ValueError('Choose an account status.')
    for key in ('customer_name','whatsapp_number','phone_number','email','notes',*SENSITIVE):
        value=body.get(key)
        if value is not None and (not isinstance(value,str) or len(value)> {'notes':255,'phone_number':20,'whatsapp_number':20,'pincode':20,'id_proof_type':50,'city':100,'state':100,'id_proof_number':100}.get(key,255)):
            raise ValueError(f'Check {key.replace("_"," ")}.')
    if isinstance(body.get('email'),str):body['email']=body['email'].strip().lower()
    if body.get('email') and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[A-Za-z]{2,}',body['email']):raise ValueError('Enter a valid email address.')
    for key in ('phone_number','whatsapp_number'):
        if body.get(key):body[key]=indian_mobile(body[key])
    if body.get('customer_name'):body['customer_name']=person_name(body['customer_name'])
    if body.get('pincode') and not re.fullmatch(r'[1-9]\d{5}',body['pincode'].strip()):raise ValueError('PIN code must be 6 digits.')
    if body.get('id_proof_number') and not re.fullmatch(r'[A-Za-z0-9 -]{4,30}',body['id_proof_number'].strip()):raise ValueError('ID number must be 4-30 letters or digits.')
    return limit,day,grace

def amount_due(entries,outstanding,today=None):
    today=today or date.today()
    due=sum(float(e.amount or 0) for e in entries if e.entry_type in ('charge','adjustment') and e.due_date and e.due_date<=today)
    payments=sum(float(e.amount or 0) for e in entries if e.entry_type=='payment')
    return round(max(0,min(float(outstanding or 0),due-payments)),2)
