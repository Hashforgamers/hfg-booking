"""Records every change made from the cafe dashboard in cafe_activity_audit, with who made it.

Self-contained and copied into hfg-dashboard, hfg-booking and hfg-onboard: keep the three the same.
A row is written after the change succeeded. A request that already wrote its own audit row is
left alone, so nothing shows twice. Logging never fails or changes the request itself.

Who: the staff token in Authorization. Many dashboard calls send the cafe's shared login there and
the staff token in X-Staff-Token, which only names the person: it grants nothing.
"""
import re
from datetime import datetime

import jwt
from flask import current_app, g, has_request_context, request
from sqlalchemy import JSON, column, event, insert, table
from sqlalchemy.engine import Engine

AUDIT = table('cafe_activity_audit', column('vendor_id'), column('actor_id'), column('actor_name'),
              column('action'), column('details', JSON), column('created_at'))
WRITES = {'POST', 'PUT', 'PATCH', 'DELETE'}

# Not a change by a person: reads sent as POST, background calls, sign-in (logged at sign-in),
# and money moves that write cafe_wallet_ledger, which the activity page lists already.
SKIP = re.compile(
    r'/(getSlotsBatch|validate|validate-meals|quote|preview|pricing-preview|check|signal|pc-remote-sessions/[^/]+/end|getJwt|unlock|refresh'
    r'|topups|refund|logout|read|send-otp|verify-otp|sync|reconcile)(/|$)'
    r'|/access/session|/desk-consoles/\d+/available$|^/api/(kiosk|admin|internal|cron|webhooks)/|webhook'
    r'|^/api/(create_order|capture_payment|release_slot|redeem-voucher)')
BACKGROUND_COMMANDS = {'screenshot', 'screen_watch'}

# First match wins. Anything else is logged under its view's name.
ACTIONS = [(re.compile(pattern), action) for pattern, action in (
    (r'/pc-remote-sessions$', 'pc.remote_control'),
    (r'/pc-whole-sessions$', 'session.started'),
    (r'^POST .*/newBooking/', 'booking.created'),
    (r'^POST .*/(bookings|bookings/direct|bookings/confirm|confirm/bookings)$', 'booking.created'),
    (r'^POST .*/bookings/cancel$|^DELETE .*/bookings/\d+$', 'booking.cancelled'),
    (r'^POST .*/bookings/no-show$', 'booking.no_show'),
    (r'^POST .*/bookings/\d+/extend$|/staff-extend$', 'session.extended'),
    (r'^POST .*/bookings/\d+/move$', 'booking.moved'),
    (r'/bookings/\d+/players', 'booking.players'),
    (r'^PUT .*/(upcoming/\d+/slot|update_booking/\d+)$', 'booking.changed'),
    (r'^POST .*/extraBooking$', 'booking.extra_time'),
    (r'^POST .*/add-meals$', 'booking.food_added'),
    (r'^POST .*/settle-pending$|/settle$', 'payment.collected'),
    (r'^POST .*/pay-at-cafe/accept$', 'booking.accepted'),
    (r'^POST .*/pay-at-cafe/reject$|/bookings/reject$', 'booking.rejected'),
    (r'/early-release$', 'session.ended_early'),
    (r'/(updateDeviceStatus/|assignConsoleToMultipleBookings$|pc-session-starts/|start-session$)', 'session.started'),
    (r'/releaseDevice/|/(staff-end|end)$', 'session.ended'),
    (r'/pc-commands$|/console-devices/.*commands$', 'pc.command'),
    (r'/pass/redeem/', 'pass.redeemed'),
    (r'^POST .*/(passes|pass_types|create-hour-pass)$', 'pass.created'),
    (r'^DELETE .*/passes/', 'pass.deleted'),
    (r'^PUT .*/passes/', 'pass.changed'),
    (r'/(console-pricing|pricing-offers|controller-pricing|squad-pricing-rules|tax-profile)(/|$)', 'pricing.changed'),
    (r'/access/(staff|role-permissions)(/|$)', 'staff.changed'),
    (r'^POST .*/addConsole$', 'station.added'),
    (r'^DELETE .*/console/', 'station.deleted'),
    (r'/(console/update/|consoles/\d+/out-of-service$|station-map$|console-screen-sizes$|online-consoles/)', 'station.changed'),
    (r'/(vendor-games|games)(/|$)', 'games.changed'),
    (r'/updateSlot$|/extendSlotWindow$', 'hours.changed'),
    (r'/(add-image|delete-image|delete-image-by-url|update-profile-image|delete-profile-image|upload-photos)(/|$)', 'photos.changed'),
    (r'^POST .*/users$', 'gamer.added'),
    (r'/(bank-details|payouts)$', 'bank.changed'),
)]

# Plain fields worth reading later. Never phones, emails, PINs, passwords, tokens or bank numbers.
BODY_FIELDS = {
    'name': 'name', 'title': 'name', 'reason': 'reason', 'note': 'note', 'status': 'status',
    'quantity': 'quantity', 'minutes': 'minutes', 'price': 'price', 'date': 'date',
    'booking_id': 'booking_id', 'bookingId': 'booking_id', 'booking_ids': 'booking_id', 'console_id': 'station',
    'consoleId': 'station', 'payment_mode': 'method', 'paymentMode': 'method', 'modeOfPayment': 'method',
    'payment_method': 'method', 'action': 'change', 'username': 'customer', 'customer_name': 'customer',
    'consumerName': 'customer',
}
PATH_FIELDS = {'booking_id': 'booking_id', 'console_id': 'station', 'user_id': 'user_id'}

_INSTALLED = False


def describe(action=None, **details):
    """Give the row for this request its own action and words, e.g. describe('menu.deleted', item='Nimbus')."""
    if has_request_context():
        g.staff_activity = (action, details)


def _claims(token):
    secret = current_app.config.get('JWT_SECRET_KEY')
    if not token or not secret:
        return {}
    try:
        return jwt.decode(token, secret, algorithms=['HS256'], options={'verify_sub': False, 'require': ['exp']})
    except jwt.InvalidTokenError:
        return {}


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _staff(claims):
    staff = claims.get('staff')
    if claims.get('scope') != 'vendor_access' or not isinstance(staff, dict) or not staff.get('id'):
        return None
    return _number(claims.get('vendor_id')), str(staff['id']), str(staff.get('name') or 'Staff')


def who():
    """(vendor_id, actor_id, actor_name) of the dashboard user on this request, or None."""
    claims = _claims((request.headers.get('Authorization') or '').removeprefix('Bearer '))
    signed_in = _staff(claims)
    if signed_in:
        return signed_in
    subject = claims.get('sub')
    if not isinstance(subject, dict) or subject.get('type') != 'vendor':
        return None
    vendor_id = _number(subject.get('id'))
    named = _staff(_claims(request.headers.get('X-Staff-Token')))
    if named and named[0] == vendor_id:
        return named
    if (request.headers.get('X-Client-Source') or '').lower() != 'dashboard':
        return None
    return vendor_id, f'login-{vendor_id}', 'Cafe login (no staff name)'


def _short(value):
    if isinstance(value, list) and value and len(value) <= 20 and all(isinstance(v, (int, str)) for v in value):
        value = ', '.join(str(v) for v in value)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)) or value == '':
        return None
    return value[:120] if isinstance(value, str) else value


def _details(answer):
    body = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    found = {}
    sources = ((answer, {'booking_id': 'booking_id', 'bookingId': 'booking_id', 'booking_ids': 'booking_id'}),
               (body, BODY_FIELDS), (request.view_args, PATH_FIELDS))
    for source, fields in sources:
        for key, name in fields.items():
            value = _short(source.get(key)) if isinstance(source, dict) else None
            if value is not None:
                found.setdefault(name, value)
    return found


def _record(response):
    if request.method not in WRITES or not 200 <= response.status_code < 300 or SKIP.search(request.path):
        return
    if getattr(g, 'staff_activity_written', False):
        return
    actor = who()
    if not actor or actor[0] is None:
        return
    vendor_id, actor_id, actor_name = actor
    args = request.view_args or {}
    target = args.get('vendor_id', args.get('vendorId'))
    if target is not None and _number(target) != vendor_id:
        return
    answer = response.get_json(silent=True) if response.is_json and not response.is_streamed else None
    if isinstance(answer, dict) and answer.get('success') is False:
        return
    action, details = getattr(g, 'staff_activity', None) or (None, {})
    details = {**({} if details else _details(answer)), **details}
    if action is None:
        line = f'{request.method} {request.path.rstrip("/")}'
        action = next((name for pattern, name in ACTIONS if pattern.search(line)), None)
        action = action or (request.endpoint or 'change').split('.')[-1]
    if action == 'pc.command' and details.get('change') in BACKGROUND_COMMANDS:
        return
    from_db = current_app.extensions['sqlalchemy']
    # The view is done: hand its connection back first, so logging never needs a second one.
    from_db.session.rollback()
    with from_db.engine.begin() as connection:
        connection.execute(insert(AUDIT).values(
            vendor_id=vendor_id, actor_id=actor_id[:80], actor_name=actor_name[:120], action=action[:64],
            details=details, created_at=datetime.utcnow()))


def _saw_statement(conn, cursor, statement, parameters, context, executemany):
    if 'INSERT INTO cafe_activity_audit' in statement and has_request_context():
        g.staff_activity_written = True


def install_staff_activity(app):
    global _INSTALLED

    @app.after_request
    def record_staff_activity(response):
        try:
            _record(response)
        except Exception:
            current_app.logger.warning('staff activity not recorded for %s %s', request.method, request.path, exc_info=True)
        return response

    if not _INSTALLED:
        event.listen(Engine, 'before_cursor_execute', _saw_statement)
        _INSTALLED = True
