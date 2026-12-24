"""Enforce migrated cafe policies before legacy checkout can collect money."""
from flask import g, request, jsonify
from sqlalchemy import text
from services.legacy_pass_checkout import is_legacy_pass_request
from db.extensions import db
from services import gamer_food_orders
from services.payment_methods import canonical_method, require_method


PLATFORM_PURPOSES = ('wallet_topup', 'game_pass', 'tournament_entry')
SELF_ORDERING_OFF_MESSAGE = "This cafe doesn't take food orders from the app. Please order at the counter."
SEPARATE_FOOD_CHECKOUT_MESSAGE = (
    "Food at this cafe is set to be paid to a separate food vendor, so it can't go on the gaming bill. "
    "To add food to bills, go to Settings \u2192 Payments \u2192 Food payment collection and choose 'Cafe collects payment'."
)


def platform_order_purpose(body):
    if 'purpose' in body:
        purpose = body['purpose']
        return purpose if purpose in PLATFORM_PURPOSES else None
    if is_legacy_pass_request(body):
        return 'game_pass'
    receipt = body.get('receipt')
    if isinstance(receipt, str) and receipt.startswith('wallet_rcpt_'):
        return 'wallet_topup'
    return None


def cafe_context_required():
    return jsonify(message='Supply vendor_id, game_id or booking_id for payment policy validation.', code='cafe_context_required'), 400


def enforce_cafe_payment_policy():
    if request.method not in ('POST', 'PUT', 'PATCH'):
        return None
    endpoint = (request.endpoint or '').split('.')[-1]
    gaming = {'create_booking', 'confirm_booking', 'new_booking', 'direct_booking',
              'kiosk_book_next_slot', 'extra_booking', 'settle_pending_booking_transactions',
              'create_order', 'generate_payment_link', 'capture_payment'}
    food = {'add_meals_to_booking'}
    if endpoint not in gaming | food:
        return None
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify(message='Invalid request body'), 400
    # Buying a pass is distinct from spending it at a cafe. Purchase verifies catalog price and owner.
    if endpoint in {'create_order', 'capture_payment'} and body.get('cafe_pass_id'):
        return None
    vendor_ids = set()
    args = request.view_args or {}
    requested_vendor = args.get('vendor_id') or body.get('vendor_id')
    if requested_vendor:
        try:
            vendor_ids.add(int(requested_vendor))
        except (ValueError, TypeError):
            return jsonify(message='Invalid cafe identifier'), 400
    game_id = body.get('game_id')
    if game_id:
        row = db.session.execute(text('SELECT vendor_id FROM available_games WHERE id=:id'), {'id':game_id}).first()
        if row:
            vendor_ids.add(row[0])
    g.meal_booking_id = gamer_food_orders.order_booking_id(body) if endpoint == 'create_order' else None
    booking_ids = g.meal_booking_id or body.get('booking_id') or args.get('booking_id')
    if booking_ids:
        booking_ids = booking_ids if isinstance(booking_ids, list) else [booking_ids]
        for bid in booking_ids:
            row = db.session.execute(text('SELECT ag.vendor_id FROM bookings b JOIN available_games ag ON ag.id=b.game_id WHERE b.id=:id'), {'id':bid}).first()
            if row:
                vendor_ids.add(row[0])
    if endpoint in {'create_order', 'generate_payment_link', 'capture_payment'} and not vendor_ids:
        if not g.meal_booking_id and not any(key in body for key in ('vendor_id', 'game_id', 'booking_id', 'cafe_pass_id')):
            if endpoint == 'create_order':
                g.platform_order_purpose = platform_order_purpose(body)
                if g.platform_order_purpose:
                    return None
            if endpoint == 'capture_payment':
                # The authenticated handler verifies the purpose on the signed order.
                g.require_platform_order = True
                return None
        return cafe_context_required()
    requested_method = canonical_method(body.get('payment_mode') or body.get('paymentType') or body.get('payment_method'))
    if endpoint in {'create_order', 'generate_payment_link', 'capture_payment'}:
        requested_method = 'payment_gateway'
    if endpoint == 'confirm_booking':
        # Confirmation derives the pass scope from the owned pass, never a client label.
        requested_method = None
    if body.get('is_pay_at_cafe') is True:
        requested_method = 'pay_at_cafe'
    for vid in vendor_ids:
        if requested_method:
            try:
                require_method(vid, requested_method)
            except ValueError as error:
                return jsonify(message=str(error), code='payment_method_disabled'), 403
        row = db.session.execute(text('SELECT settings FROM cafe_payment_policies WHERE vendor_id=:vid'), {'vid':vid}).first()
        if row and (endpoint in food or g.meal_booking_id):
            settings = row[0]
            # food_ordering only governs gamer self-ordering; staff may still bill food
            # unless a separate food vendor collects payment directly.
            if (settings or {}).get('food_collection') == 'vendor':
                return jsonify(message=SEPARATE_FOOD_CHECKOUT_MESSAGE, code='separate_food_checkout'), 403
            if g.meal_booking_id and (settings or {}).get('food_ordering') is False:
                return jsonify(message=SELF_ORDERING_OFF_MESSAGE, code='food_ordering_off'), 403
    return None
