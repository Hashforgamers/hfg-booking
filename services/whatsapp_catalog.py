"""Hash-managed WhatsApp message catalog.

Cafes never pick or configure Meta templates. Every message a cafe can send maps to one
template that Hash owns, submits to Meta once from the super-admin, and keeps approved.
Hash can point a message at a different approved template with the CATALOG config key:
{"confirmation": {"template": "my_name", "language": "en", "fields": ["customer", ...]}}.
"""
import json
import re
import unicodedata
from datetime import date, datetime, time
from sqlalchemy import text
from db.extensions import db

WEBSITE_URL = 'https://www.hashforgamers.com'

# Values the platform can fill in. "message" is the cafe's own text for updates, offers and campaigns.
FIELD_TOKENS = {'customer', 'cafe', 'booking_id', 'date', 'time', 'date and time', 'booking_url', 'message',
                'amount', 'payment', 'plan', 'valid_until', 'due_date'}

# The sender name on WhatsApp is always Hash for Gamers, so every message opens with the cafe's own name.
# Meta rules to keep in mind: a body may not start or end with a variable, short bodies may not hold
# many variables, and an approved body cannot change without a new review, so a rewrite needs a new name.
CATALOG = {
    'confirmation': dict(
        purpose='confirmations', title='Booking confirmations (front desk)', category='UTILITY',
        description='Sent as soon as you book a gamer from the dashboard, walk-ins included.',
        template='hash_desk_booking_confirmed', language='en',
        fields=['cafe', 'customer', 'date', 'time', 'booking_id'],
        body='Booking confirmed at *{{1}}*\n\nDear {{2}},\n\nYour gaming session has been booked by our front desk.\n\n'
             'Date: {{3}}\nTime: {{4}}\nBooking ID: {{5}}\n\nWe look forward to hosting you.'),
    # Meta filed a "Thank you for booking online" version as marketing, so keep this to plain facts.
    'app_confirmation': dict(
        purpose='confirmations', title='Booking confirmations (Hash app and booking link)', category='UTILITY',
        description='Sent as soon as an online booking is confirmed.',
        template='hash_app_booking_confirmed', language='en',
        fields=['cafe', 'customer', 'date', 'time', 'booking_id'],
        body='Booking confirmed at *{{1}}*\n\nDear {{2}},\n\nYour online booking has been confirmed.\n\n'
             'Date: {{3}}\nTime: {{4}}\nBooking ID: {{5}}\n\nPlease quote your Booking ID at the front desk on arrival.'),
    'reminder': dict(
        purpose='reminders', title='Session reminders', category='UTILITY',
        description='A reminder before the session starts, so fewer gamers miss their slot.',
        template='hash_session_reminder', language='en',
        fields=['cafe', 'customer', 'date', 'time', 'booking_id'],
        body='Session reminder from *{{1}}*\n\nDear {{2}},\n\nThis is a reminder of your upcoming gaming session.\n\n'
             'Date: {{3}}\nTime: {{4}}\nBooking ID: {{5}}\n\nPlease arrive a few minutes early so that you can start on time.'),
    'cancellation': dict(
        purpose='cancellations', title='Booking cancellations', category='UTILITY',
        description='Sent when a confirmed booking is cancelled before it starts.',
        template='hash_booking_cancelled', language='en',
        fields=['cafe', 'customer', 'date', 'time', 'booking_id'],
        body='Booking cancelled at *{{1}}*\n\nDear {{2}},\n\nThe following booking has been cancelled.\n\n'
             'Date: {{3}}\nTime: {{4}}\nBooking ID: {{5}}\n\nFor any question about this cancellation or a refund, please contact the cafe with your Booking ID.'),
    'invoice': dict(
        purpose='invoices', title='Session bills', category='UTILITY',
        description='Sent after the session ends and the bill is fully paid, with the final amount.',
        template='hash_session_bill', language='en',
        fields=['cafe', 'customer', 'booking_id', 'date and time', 'amount', 'payment'],
        body='Bill summary from *{{1}}*\n\nDear {{2}},\n\nThank you for your visit. Your payment has been received in full.\n\n'
             'Booking ID: {{3}}\nSession: {{4}}\nAmount paid: {{5}}\nPayment method: {{6}}\n\n'
             'Please keep this message for your records. For a tax invoice, please contact the cafe.'),
    'membership': dict(
        purpose='memberships', title='Membership and pass activation', category='UTILITY',
        description='Sent when a gamer buys a membership or a pass.',
        template='hash_membership_active', language='en',
        fields=['cafe', 'customer', 'plan', 'valid_until', 'amount'],
        body='Membership details from *{{1}}*\n\nDear {{2}},\n\nThank you for your purchase. Your plan is confirmed.\n\n'
             'Plan: {{3}}\nValid until: {{4}}\nAmount paid: {{5}}\n\nPlease share your registered mobile number at the front desk to use your benefits.'),
    'membership_expiry': dict(
        purpose='memberships', title='Membership and pass expiry', category='UTILITY',
        description='Sent once, up to 3 days before a membership or a pass ends.',
        template='hash_membership_expiring', language='en',
        fields=['cafe', 'customer', 'plan', 'valid_until'],
        body='Membership notice from *{{1}}*\n\nDear {{2}},\n\nYour current plan is about to end.\n\n'
             'Plan: {{3}}\nValid until: {{4}}\n\nPlease use any remaining benefits before this date. For help with your plan, please contact the front desk.'),
    'credit_due': dict(
        purpose='credit_dues', title='Credit payment reminders', category='UTILITY',
        description='Sent on the due date to gamers who play on monthly credit and still owe money.',
        template='hash_credit_payment_due', language='en',
        fields=['cafe', 'customer', 'amount', 'due_date'],
        body='Payment reminder from *{{1}}*\n\nDear {{2}},\n\nA payment is due on your gaming credit account.\n\n'
             'Amount due: {{3}}\nDue date: {{4}}\n\nPlease pay at the front desk. If you have already paid, please ignore this message.'),
    'booking_link': dict(
        purpose='booking_link', title='Instant booking-link replies', category='UTILITY',
        description='When a gamer messages BOOK with your code, they get your booking page right away.',
        template='hash_booking_page', language='en',
        fields=['cafe', 'booking_url'],
        body='Thank you for contacting *{{1}}*.\n\nHere is the booking page you asked for:\n{{2}}\n\n'
             'You can check live availability, choose your slot and confirm your booking there.'),
    'update': dict(
        purpose='updates', title='Customer updates', category='UTILITY',
        description='Send a gamer a one-off note, like a delay or a change.',
        template='hash_visit_update', language='en',
        fields=['cafe', 'customer', 'message'],
        body='Update from *{{1}}*\n\nDear {{2}},\n\nWe have an update about your visit or booking:\n\n{{3}}\n\n'
             'If you have any question, please contact the front desk. Thank you for your understanding.'),
    'promotion': dict(
        purpose='promotions', title='Offers', category='MARKETING',
        description='Send one offer to a gamer who agreed to hear about them.',
        template='hash_special_offer', language='en',
        fields=['cafe', 'customer', 'message', 'booking_url'],
        body='A special offer from *{{1}}*\n\nDear {{2}},\n\nWe are pleased to share this offer with you:\n\n{{3}}\n\n'
             'Book your slot: {{4}}\n\nReply STOP if you do not wish to receive offers.'),
    'campaign': dict(
        purpose='promotions', title='Campaigns', category='MARKETING',
        description='Used when you message a group of gamers from the Gamers page.',
        template='hash_cafe_campaign', language='en',
        fields=['cafe', 'customer', 'message', 'booking_url'],
        body='News from *{{1}}*\n\nDear {{2}},\n\n{{3}}\n\nReserve your place here: {{4}}\n\n'
             'We look forward to welcoming you. Reply STOP if you do not wish to receive these messages.'),
}
KINDS = tuple(CATALOG)

# Ready-made campaign texts. They fill the message slot of the approved campaign template,
# so new campaign ideas never need another Meta approval. [Brackets] are filled by the cafe.
CAMPAIGN_PRESETS = [
    dict(id='weekend', title='Weekend offer', audience='regulars',
         text='Get [20%] off all gaming slots this weekend. Show this message at the counter.'),
    dict(id='comeback', title='We miss you', audience='lapsed',
         text='It’s been a while! Come back this week and get [1 hour free] on your next session.'),
    dict(id='happy_hours', title='Happy hours', audience='all',
         text='Happy hours are on: [Mon to Fri, 12 to 4 PM] at [₹49 per hour].'),
    dict(id='tournament', title='Tournament night', audience='regulars',
         text='Join our [Valorant] tournament on [Saturday at 8 PM]. Prize pool [₹5,000]. Limited spots.'),
    dict(id='new_games', title='New games arrived', audience='all',
         text='New in the cafe: [EA FC 26 and GTA V on PS5]. Be the first to play.'),
]
FOOTER = 'Hash for Gamers'
SAMPLE = {'customer': 'Rahul', 'cafe': 'Your Cafe', 'booking_id': '10234', 'date': 'Sat, 6 Dec', 'time': '7:30 PM',
          'date and time': 'Sat, 6 Dec, 7:30 PM', 'booking_url': WEBSITE_URL + '/book/your-cafe-1',
          'message': 'Tonight’s tournament starts at 8 PM.', 'amount': '₹250', 'payment': 'UPI', 'plan': 'Pro Monthly',
          'valid_until': 'Mon, 5 Jan', 'due_date': 'Fri, 5 Dec'}


def _settings():
    from services.whatsapp import settings
    return settings()


def overrides(raw=None):
    """Validated CATALOG overrides from Hash config. Invalid entries are ignored at read time."""
    raw = _settings().get('CATALOG', '') if raw is None else raw
    try:
        data = json.loads(raw or '{}')
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    clean = {}
    for kind, row in data.items():
        try:
            clean[kind] = validate_override(kind, row)
        except ValueError:
            continue
    return clean


def validate_override(kind, row):
    if kind not in CATALOG or not isinstance(row, dict) or set(row) - {'template', 'language', 'fields'}:
        raise ValueError(f'Unknown message type or setting: {kind}')
    out = {}
    if 'template' in row:
        if not re.fullmatch(r'[a-z0-9_]{1,512}', str(row['template'])):
            raise ValueError('Template names use lowercase letters, digits and underscores.')
        out['template'] = row['template']
    if 'language' in row:
        if not re.fullmatch(r'[A-Za-z_]{2,15}', str(row['language'])):
            raise ValueError('Use a Meta language code such as en or en_US.')
        out['language'] = row['language']
    if 'fields' in row:
        fields = row['fields']
        if not isinstance(fields, list) or len(fields) > 10 or any(not isinstance(f, str) or f.lower() not in FIELD_TOKENS for f in fields):
            raise ValueError('Fields must come from: ' + ', '.join(sorted(FIELD_TOKENS)) + '.')
        out['fields'] = [f.lower() for f in fields]
    return out


def entry(kind):
    base = dict(CATALOG[kind], kind=kind)
    base.update(overrides().get(kind, {}))
    return base


def statuses():
    rows = db.session.execute(text('SELECT kind,template,language,status,detail,checked_at FROM whatsapp_template_status')).mappings().all()
    return {r['kind']: dict(r) for r in rows}


def ready(kind, status_rows=None, legacy=None):
    """A message type can send when the shared sender is live and its template is approved."""
    from services.whatsapp import configured, templates
    if not configured():
        return False
    item = entry(kind)
    status_rows = statuses() if status_rows is None else status_rows
    row = status_rows.get(kind)
    if row and row['status'] == 'APPROVED' and (row['template'], row['language']) == (item['template'], item['language']):
        return True
    # A template Hash already listed in the legacy allowlist is treated as approved.
    legacy = templates() if legacy is None else legacy
    return any(t['name'] == item['template'] and t['language'] == item['language'] for t in legacy)


def render(kind, values):
    body = entry(kind)['body'] if kind in CATALOG and not overrides().get(kind, {}).get('template') else None
    if body is None:
        return ' · '.join(str(v) for v in values)
    for i, value in enumerate(values, start=1):
        body = body.replace('{{%d}}' % i, str(value))
    return body


def preview(kind, cafe=None, url=None, message=None):
    item = entry(kind)
    tokens = dict(SAMPLE)
    if cafe:
        tokens['cafe'] = cafe
    if url:
        tokens['booking_url'] = url
    if message:
        tokens['message'] = message
    return render(kind, [tokens.get(f, '') for f in item['fields']])


def clean_text(value, limit=300):
    """Meta rejects parameters with new lines, tabs or more than four spaces in a row."""
    value = re.sub(r'\s+', ' ', str(value or '')).strip()
    if len(value) > limit:
        raise ValueError(f'Keep the message under {limit} characters.')
    return value


def slugify(value):
    value = unicodedata.normalize('NFKD', str(value or ''))
    value = ''.join(c for c in value if not unicodedata.combining(c)).lower().replace('&', ' and ')
    value = re.sub(r'[^a-z0-9]+', '-', value).strip('-')[:70].rstrip('-')
    return value


def booking_url(vendor_id, cafe_name=None, custom=None):
    """The cafe's public Hash booking page. The website resolves /book/<slug>-<id> by the id."""
    if custom:
        return custom
    import os
    base = (os.getenv('HFG_WEBSITE_URL') or WEBSITE_URL).rstrip('/')
    slug = slugify(cafe_name)
    return f"{base}/book/{slug + '-' if slug else ''}{vendor_id}"


def format_date(value):
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime('%a, ') + str(value.day) + value.strftime(' %b')
    return str(value)


def format_money(value):
    value = round(float(value or 0), 2)
    return f'₹{value:,.0f}' if value == int(value) else f'₹{value:,.2f}'


def format_time(value):
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time):
        hour = value.hour % 12 or 12
        return f"{hour}:{value.minute:02d} {'AM' if value.hour < 12 else 'PM'}"
    return str(value)


def meta_component(kind):
    """Template definition Hash submits to Meta, with sample values for review."""
    item = CATALOG[kind]
    samples = [SAMPLE[f] for f in item['fields']]
    return dict(name=item['template'], language=item['language'], category=item['category'],
                components=[dict(type='BODY', text=item['body'], example={'body_text': [samples]}),
                            dict(type='FOOTER', text=FOOTER)])
