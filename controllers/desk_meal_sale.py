"""Food and drinks sold at the desk without a gaming session.

A sale is one ``transactions`` row with ``booking_type='meals_only'`` and no
booking, so it shows in the transaction report, today's earnings and the
payment-mode totals like any other desk payment. The items are kept in
``desk_meal_sales``. Bills are whole rupees.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from db.extensions import db
from services.vendor_access import require_vendor_permission

desk_meal_sale = Blueprint("desk_meal_sale", __name__)

BOOKING_TYPE = "meals_only"
PAYMENT_MODES = {"cash": "cash", "upi": "upi", "card": "card"}
MAX_LINES = 50
MAX_QUANTITY = 99
IST = timezone(timedelta(hours=5, minutes=30))
WALK_IN = "Walk-in customer"


class SaleError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@desk_meal_sale.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@desk_meal_sale.errorhandler(SQLAlchemyError)
def database_error(error):
    db.session.rollback()
    current_app.logger.exception("Desk meal sale database request failed")
    if getattr(getattr(error, "orig", None), "pgcode", None) == "42P01":
        return jsonify(success=False, error="Food sales need the latest booking database migration (20261221_desk_meal_sales.sql)."), 503
    return jsonify(success=False, error="Could not save the sale. Nothing was charged. Please retry."), 503


def whole_rupees(value):
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _actor():
    claims = getattr(g, "vendor_claims", None) or {}
    staff = claims.get("staff") if isinstance(claims.get("staff"), dict) else {}
    return {
        "staff_id": str(staff.get("id") or staff.get("staff_id") or "") or None,
        "staff_name": staff.get("name"),
        "staff_role": staff.get("role"),
    }


def _gst(vendor_id, amount):
    """Same rules as booking_controller.calculate_gst_breakdown."""
    amount = float(amount)
    out = dict(taxable_amount=amount, gst_rate=0.0, cgst_amount=0.0, sgst_amount=0.0,
               igst_amount=0.0, total_with_tax=amount)
    if amount <= 0:
        return out
    profile = db.session.execute(text("""SELECT gst_registered, gst_enabled, gst_rate, tax_inclusive,
        state_code, place_of_supply_state_code FROM vendor_tax_profiles WHERE vendor_id=:v LIMIT 1"""),
        {"v": vendor_id}).mappings().first()
    rate = float((profile or {}).get("gst_rate") or 0)
    if not profile or not profile["gst_registered"] or not profile["gst_enabled"] or rate <= 0:
        return out
    if profile["tax_inclusive"]:
        taxable = round(amount / (1 + rate / 100.0), 2)
        tax = round(amount - taxable, 2)
        total = round(amount, 2)
    else:
        taxable = round(amount, 2)
        tax = round(taxable * rate / 100.0, 2)
        total = round(taxable + tax, 2)
    same_state = bool(profile["state_code"] and profile["place_of_supply_state_code"]
                      and str(profile["state_code"]) == str(profile["place_of_supply_state_code"]))
    cgst = round(tax / 2.0, 2) if same_state else 0.0
    sgst = round(tax - cgst, 2) if same_state else 0.0
    return dict(taxable_amount=taxable, gst_rate=rate, cgst_amount=cgst, sgst_amount=sgst,
                igst_amount=0.0 if same_state else tax, total_with_tax=total)


def _parse(data):
    lines = data.get("items")
    if not isinstance(lines, list) or not lines:
        raise SaleError("Add at least one item.")
    if len(lines) > MAX_LINES:
        raise SaleError("Too many items in one sale.")
    wanted = {}
    for line in lines:
        try:
            item_id = int(line.get("menu_item_id"))
            qty = int(line.get("quantity", 1))
        except (AttributeError, TypeError, ValueError):
            raise SaleError("Each item needs a menu item and a whole quantity.")
        if qty <= 0 or qty > MAX_QUANTITY:
            raise SaleError(f"Quantity must be between 1 and {MAX_QUANTITY}.")
        wanted[item_id] = wanted.get(item_id, 0) + qty
    mode = PAYMENT_MODES.get(str(data.get("mode_of_payment") or "").strip().lower())
    if not mode:
        raise SaleError("Choose cash, UPI or card.")
    try:
        discount = Decimal(str(data.get("discount") or 0))
    except InvalidOperation:
        raise SaleError("Discount must be whole rupees.")
    if not discount.is_finite() or discount < 0 or discount != discount.to_integral_value():
        raise SaleError("Discount must be whole rupees.")
    key = str(data.get("idempotency_key") or "").strip()
    if not 8 <= len(key) <= 80:
        raise SaleError("Missing request key. Reload the page and try again.")
    name = re.sub(r"\s+", " ", str(data.get("customer_name") or "")).strip()[:120] or WALK_IN
    phone = re.sub(r"[^\d+]", "", str(data.get("customer_phone") or ""))[:20] or None
    if phone and len(re.sub(r"\D", "", phone)) < 10:
        raise SaleError("Enter a 10-digit phone number, or leave it empty.")
    return wanted, mode, int(discount), key, name, phone


def _picked_user(vendor_id, value):
    """The gamer staff picked from search, if they are one of this cafe's gamers."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 2147483647:
        return None
    from services.cafe_gamers import is_cafe_gamer
    return value if is_cafe_gamer(db.session, vendor_id, value) else None


def _find_user(phone):
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)[-10:]
    return db.session.execute(text("""SELECT parent_id FROM contact_info
        WHERE parent_type='user' AND right(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'), 10)=:d
        ORDER BY parent_id LIMIT 1"""), {"d": digits}).scalar()


def _sale_json(row):
    return {
        "id": int(row["id"]), "transaction_id": int(row["transaction_id"]),
        "customer_name": row["customer_name"], "customer_phone": row["customer_phone"],
        "user_id": row["user_id"], "items": row["items"], "subtotal": int(row["subtotal"]),
        "discount": int(row["discount"]), "total": int(row["total"]),
        "collect": int(row["collect"]), "mode_of_payment": row["mode_of_payment"],
        "staff_name": row["staff_name"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }


SALE_SELECT = """SELECT s.id, s.transaction_id, s.customer_name, s.customer_phone, s.user_id, s.items,
    s.subtotal, s.discount, s.total, s.mode_of_payment, s.staff_name, s.created_at,
    GREATEST(s.total, ROUND(COALESCE(NULLIF(t.total_with_tax + COALESCE((SELECT SUM(c.total_with_tax) FROM transactions c
        WHERE c.vendor_id=t.vendor_id AND c.booking_date=t.booking_date AND c.reference_id='split:' || t.id
        AND c.amount > 0), 0), 0), s.total)::numeric))::int AS collect
    FROM desk_meal_sales s JOIN transactions t ON t.id=s.transaction_id"""


def _existing(vendor_id, key):
    row = db.session.execute(text(SALE_SELECT + " WHERE s.vendor_id=:v AND s.idempotency_key=:k"),
                             {"v": vendor_id, "k": key}).mappings().first()
    return _sale_json(row) if row else None


def create_sale(vendor_id, data):
    wanted, mode, discount, key, name, phone = _parse(data)
    # Paid in more than one way: [{mode, amount}].
    from services import desk_payments
    try:
        parts = desk_payments.parse_parts(data.get("payments"))
    except desk_payments.PaymentError as error:
        raise SaleError(error.message, error.status)
    already = _existing(vendor_id, key)
    if already:
        return already, False
    menu = db.session.execute(text("""SELECT m.id, m.name, m.price, m.stock_quantity, m.stock_unit
        FROM extra_service_menus m JOIN extra_service_categories c ON c.id=m.category_id
        WHERE m.id = ANY(:ids) AND c.vendor_id=:v AND m.is_active IS TRUE AND c.is_active IS TRUE
        ORDER BY m.id FOR UPDATE OF m"""), {"ids": list(wanted), "v": vendor_id}).mappings().all()
    menu = {int(r["id"]): r for r in menu}
    missing = [i for i in wanted if i not in menu]
    if missing:
        raise SaleError("An item is no longer on this cafe's menu. Refresh the menu and try again.", 409)
    items, gross = [], Decimal("0")
    for item_id, qty in wanted.items():
        row = menu[item_id]
        stock = row["stock_quantity"]
        if stock is not None and int(stock) < qty:
            raise SaleError(f"Only {int(stock)} {row['stock_unit'] or 'units'} of {row['name']} left.", 409)
        price = Decimal(str(row["price"] or 0))
        line_total = price * qty
        gross += line_total
        items.append({"menu_item_id": item_id, "name": row["name"], "quantity": qty,
                      "unit_price": float(price), "total_price": float(line_total)})
    subtotal = whole_rupees(gross)
    if subtotal <= 0:
        raise SaleError("These items have no price. Set prices in Food & Extras first.")
    if discount > subtotal:
        raise SaleError("Discount can't be more than the bill.")
    picked = _picked_user(vendor_id, data.get("customer_id"))
    user_id = picked or _find_user(phone)
    member_discount = 0
    if data.get("apply_membership") is True and phone and not picked:
        from services.member_profiles import find_customer
        user_id = find_customer(vendor_id, phone) or user_id
    if data.get("apply_membership") is True and user_id:
        # Cafe membership: the plan's food % comes off the bill, after any staff discount.
        from services.memberships import active_membership, rupees
        member = active_membership(vendor_id, user_id, datetime.now(IST).date())
        if member:
            member_discount = min(subtotal - discount,
                                  rupees(Decimal(subtotal - discount) * int(member["plan"].get("food_discount_percent") or 0) / 100))
    discount += member_discount
    expected = data.get("expected_total")
    total = subtotal - discount
    if expected is not None:
        try:
            if int(Decimal(str(expected))) != total:
                raise SaleError(f"Prices changed. The bill is now ₹{total}. Check and confirm again.", 409)
        except (InvalidOperation, ValueError):
            raise SaleError("Invalid bill total.")
    for item_id, qty in wanted.items():
        if menu[item_id]["stock_quantity"] is not None:
            db.session.execute(text("UPDATE extra_service_menus SET stock_quantity=GREATEST(0, stock_quantity-:q) WHERE id=:id"),
                               {"q": qty, "id": item_id})

    actor = _actor()
    gst = _gst(vendor_id, total)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    tx_id = db.session.execute(text("""INSERT INTO transactions(booking_id, vendor_id, user_id, booked_date,
        booking_date, booking_time, user_name, amount, original_amount, discounted_amount, mode_of_payment,
        payment_use_case, booking_type, settlement_status, source_channel, initiated_by_staff_id,
        initiated_by_staff_name, initiated_by_staff_role, base_amount, meals_amount, controller_amount,
        waive_off_amount, app_fee_amount, taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount,
        total_with_tax, reference_id, created_at, updated_at)
        VALUES (NULL, :v, :u, :day, :d, :t, :name, :amount, :orig, :disc, :mode, :mode, :kind, 'completed',
        'dashboard', :sid, :sname, :srole, 0, :orig, 0, :disc, 0, :taxable, :rate, :cgst, :sgst, :igst,
        :twt, :ref, :now, :now) RETURNING id"""), {
        "v": vendor_id, "u": user_id, "day": now.replace(tzinfo=timezone.utc).astimezone(IST).date(),
        "d": now.date(), "t": now.time(), "name": name, "amount": float(total), "orig": float(subtotal),
        "disc": float(discount), "mode": mode, "kind": BOOKING_TYPE, "sid": actor["staff_id"],
        "sname": actor["staff_name"], "srole": actor["staff_role"], "taxable": gst["taxable_amount"],
        "rate": gst["gst_rate"], "cgst": gst["cgst_amount"], "sgst": gst["sgst_amount"],
        "igst": gst["igst_amount"], "twt": gst["total_with_tax"], "ref": f"meal-sale:{key}"[:100], "now": now,
    }).scalar()
    db.session.execute(text("""INSERT INTO desk_meal_sales(vendor_id, transaction_id, user_id, customer_name,
        customer_phone, items, subtotal, discount, total, mode_of_payment, idempotency_key, staff_id, staff_name)
        VALUES (:v, :tx, :u, :name, :phone, CAST(:items AS jsonb), :sub, :disc, :total, :mode, :key, :sid, :sname)"""), {
        "v": vendor_id, "tx": tx_id, "u": user_id, "name": name, "phone": phone,
        "items": json.dumps(items), "sub": subtotal, "disc": discount, "total": total,
        "mode": max(parts, key=parts.get) if parts else mode, "key": key, "sid": actor["staff_id"], "sname": actor["staff_name"],
    })
    if parts:
        try:
            desk_payments.allocate_ids([tx_id], parts, before_tax=True)
        except desk_payments.PaymentError as error:
            raise SaleError(error.message, error.status)
    sale = _existing(vendor_id, key)
    sale["member_discount"] = member_discount
    return sale, True


@desk_meal_sale.post("/vendor/<int:vendor_id>/meal-sales")
@require_vendor_permission("booking.manage")
def post_sale(vendor_id):
    data = request.get_json(silent=True) or {}
    try:
        sale, created = create_sale(vendor_id, data)
        db.session.commit()
    except SaleError as error:
        db.session.rollback()
        return jsonify(success=False, error=str(error)), error.status
    except IntegrityError:
        # The same request was saved by a parallel click; return that sale.
        db.session.rollback()
        sale = _existing(vendor_id, str(data.get("idempotency_key") or "").strip())
        if not sale:
            raise
        created = False
    if created:
        socketio = current_app.extensions.get("socketio")
        if socketio:
            payload = {"vendorId": int(vendor_id), "event": "meal_sale_recorded", "sale_id": sale["id"],
                       "transaction_id": sale["transaction_id"], "amount": sale["total"]}
            try:
                socketio.emit("desk_meal_sale", payload, to=f"vendor_{int(vendor_id)}")
            except Exception:
                current_app.logger.warning("desk_meal_sale: socket emit failed for vendor %s", vendor_id)
    return jsonify(success=True, sale=sale), 201 if created else 200


def sale_returns(sale_ids):
    """{sale_id: {"returned": {menu_item_id: qty}, "refunded": rupees}}; empty before the migration."""
    if not sale_ids or not db.session.execute(text("SELECT to_regclass('meal_returns')")).scalar():
        return {}
    out = {}
    for row in db.session.execute(text("""SELECT meal_sale_id, menu_item_id, SUM(quantity) AS qty, SUM(refunded) AS refunded
        FROM meal_returns WHERE meal_sale_id = ANY(:ids) GROUP BY meal_sale_id, menu_item_id"""),
            {"ids": [int(i) for i in sale_ids]}).mappings():
        entry = out.setdefault(int(row["meal_sale_id"]), {"returned": {}, "refunded": 0})
        entry["returned"][str(row["menu_item_id"])] = int(row["qty"])
        entry["refunded"] += int(row["refunded"] or 0)
    return out


@desk_meal_sale.get("/vendor/<int:vendor_id>/meal-sales")
@require_vendor_permission("booking.manage")
def list_sales(vendor_id):
    """Sales made today (IST), newest first."""
    start_ist = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.session.execute(text(SALE_SELECT + """ WHERE s.vendor_id=:v AND s.created_at >= :start
        ORDER BY s.created_at DESC, s.id DESC LIMIT 100"""), {"v": vendor_id, "start": start_ist}).mappings().all()
    sales = [_sale_json(r) for r in rows]
    # Items handed back later (controllers/meal_returns.py); 'refunded' is what was paid back.
    returns = sale_returns([s["id"] for s in sales])
    for sale in sales:
        back = returns.get(sale["id"], {})
        sale["returned"] = back.get("returned", {})
        sale["refunded"] = int(back.get("refunded", 0))
    return jsonify(success=True, sales=sales, total=sum(s["total"] - s["refunded"] for s in sales))
