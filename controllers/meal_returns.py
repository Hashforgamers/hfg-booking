"""Returns of food, drinks and other extras.

A customer ordered 5 Coke, drank 4 and hands 1 back. Staff return 1 and:

* the line keeps the net amount: ``booking_extra_services.quantity`` and
  ``total_price`` go down and ``returned_quantity`` goes up, so the bill, reports
  and analytics that read those columns see what was kept;
* the item goes back into stock when stock is tracked (``restock`` defaults to true);
* the money, in whole rupees (unit price x quantity, rounded half up):
  - unpaid: it comes off the booking's pending meal charges (``additional_meals`` /
    pay-at-cafe rows still pending), newest first, so the desk collects less at
    checkout and nothing extra appears in the reports;
  - already paid (nothing pending left to reduce): a negative ``transactions`` row
    with ``booking_type='meal_return'`` and status ``completed`` is added, the same
    way cancellations record refunds, so today's earnings and the transaction report
    drop by what was handed back. Cash refunds need an open cash-drawer shift.
* ``meal_returns`` keeps one audit row per returned line (who, why, how much).

Food and drinks only sales (``desk_meal_sales``) are always paid, so a return there
is always a refund row; the sale itself is left as recorded and its returns are read
from ``meal_returns``.
"""
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from controllers.desk_meal_sale import IST, _actor, _gst, sale_returns, whole_rupees
from db.extensions import db
from services.vendor_access import require_vendor_permission

meal_returns = Blueprint("meal_returns", __name__)

RETURN_TYPE = "meal_return"
REFUND_MODES = {"cash", "upi", "card"}
MAX_LINES = 50
MAX_QUANTITY = 99
MIGRATION = "20261221_meal_returns.sql"


class ReturnError(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


@meal_returns.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@meal_returns.errorhandler(SQLAlchemyError)
def database_error(error):
    db.session.rollback()
    current_app.logger.exception("Meal return database request failed")
    if getattr(getattr(error, "orig", None), "pgcode", None) in {"42P01", "42703"}:
        return jsonify(success=False, error=f"Returns need the latest booking database migration ({MIGRATION})."), 503
    return jsonify(success=False, error="Could not save the return. The bill was not changed. Please retry."), 503


def _fail(error):
    db.session.rollback()
    body = {"success": False, "error": str(error), "message": str(error)}
    if error.code:
        body["code"] = error.code
    return jsonify(body), error.status


# ------------------------------------------------------------------ request parsing

def _parse(data, sale=False):
    lines = data.get("items")
    if not isinstance(lines, list) or not lines:
        raise ReturnError("Choose at least one item to return.")
    if len(lines) > MAX_LINES:
        raise ReturnError("Too many items in one return.")
    wanted = []
    for line in lines:
        if not isinstance(line, dict):
            raise ReturnError("Each item needs a line or menu item and a whole quantity.")
        try:
            qty = line.get("quantity", 1)
            if isinstance(qty, bool) or Decimal(str(qty)) != Decimal(str(qty)).to_integral_value():
                raise ValueError
            qty = int(Decimal(str(qty)))
            line_id = line.get("booking_extra_service_id")
            line_id = int(line_id) if line_id not in (None, "") and not sale else None
            item_id = line.get("menu_item_id")
            item_id = int(item_id) if item_id not in (None, "") else None
        except (TypeError, ValueError, ArithmeticError):
            raise ReturnError("Each item needs a line or menu item and a whole quantity.")
        if line_id is None and item_id is None:
            raise ReturnError("Each item needs a line or menu item and a whole quantity.")
        if qty <= 0 or qty > MAX_QUANTITY:
            raise ReturnError(f"Quantity must be between 1 and {MAX_QUANTITY}.")
        wanted.append({"line_id": line_id, "menu_item_id": item_id, "quantity": qty})
    mode = data.get("refund_mode")
    mode = str(mode).strip().lower() if mode not in (None, "") else None
    if mode is not None and mode not in REFUND_MODES:
        raise ReturnError("Refund by cash, UPI or card.")
    reason = " ".join(str(data.get("reason") or "").split())[:200] or None
    restock = data.get("restock", True)
    restock = not (restock is False or str(restock).strip().lower() in {"false", "0", "no"})
    key = str(data.get("idempotency_key") or "").strip() or None
    if key is not None and not 8 <= len(key) <= 80:
        raise ReturnError("Invalid request key. Reload the page and try again.")
    return wanted, mode, reason, restock, key


def _restock(quantities):
    """quantities: {menu_item_id: qty}. Adds back only where stock is tracked."""
    for item_id, qty in quantities.items():
        if item_id is None or qty <= 0:
            continue
        db.session.execute(text("""UPDATE extra_service_menus SET stock_quantity = stock_quantity + :q
            WHERE id = :id AND stock_quantity IS NOT NULL"""), {"q": int(qty), "id": int(item_id)})


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _refund_row(vendor_id, *, booking_id, user_id, user_name, amount, mode, reference):
    """Negative completed transaction for money handed back. Returns its id."""
    from services.cash_shift_guard import ShiftRequired, require_cash_shift
    try:
        require_cash_shift(vendor_id, mode)  # cash comes out of the drawer
    except ShiftRequired as exc:
        raise ReturnError(exc.message, 409, code="shift_required")
    actor = _actor()
    gst = _gst(vendor_id, amount)
    now = _now()
    return db.session.execute(text("""INSERT INTO transactions(booking_id, vendor_id, user_id, booked_date,
        booking_date, booking_time, user_name, amount, original_amount, discounted_amount, mode_of_payment,
        payment_use_case, booking_type, settlement_status, source_channel, initiated_by_staff_id,
        initiated_by_staff_name, initiated_by_staff_role, base_amount, meals_amount, controller_amount,
        waive_off_amount, app_fee_amount, taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount,
        total_with_tax, reference_id, created_at, updated_at)
        VALUES (:b, :v, :u, :day, :d, :t, :name, :amount, :amount, 0, :mode, :mode, :kind, 'completed',
        'dashboard', :sid, :sname, :srole, 0, :amount, 0, 0, 0, :taxable, :rate, :cgst, :sgst, :igst,
        :twt, :ref, :now, :now) RETURNING id"""), {
        "b": booking_id, "v": vendor_id, "u": user_id,
        "day": now.replace(tzinfo=timezone.utc).astimezone(IST).date(), "d": now.date(), "t": now.time(),
        "name": (user_name or "Customer")[:255], "amount": -float(amount), "mode": mode, "kind": RETURN_TYPE,
        "sid": actor["staff_id"], "sname": actor["staff_name"], "srole": actor["staff_role"],
        "taxable": -gst["taxable_amount"], "rate": gst["gst_rate"], "cgst": -gst["cgst_amount"],
        "sgst": -gst["sgst_amount"], "igst": -gst["igst_amount"], "twt": -gst["total_with_tax"],
        "ref": reference[:100], "now": now,
    }).scalar()


def _log(vendor_id, rows, *, booking_id=None, sale_id=None, refund_tx=None, refund_mode=None,
         restock=True, reason=None, key=None):
    actor = _actor()
    for row in rows:
        db.session.execute(text("""INSERT INTO meal_returns(vendor_id, booking_id, booking_extra_service_id,
            meal_sale_id, menu_item_id, item_name, quantity, unit_price, amount, bill_reduced, refunded,
            refund_transaction_id, refund_mode, restocked, reason, idempotency_key, staff_id, staff_name)
            VALUES (:v, :b, :line, :sale, :item, :name, :q, :price, :amount, :reduced, :refunded, :tx, :mode,
            :restocked, :reason, :key, :sid, :sname)"""), {
            "v": vendor_id, "b": booking_id, "line": row.get("line_id"), "sale": sale_id,
            "item": row.get("menu_item_id"), "name": row.get("name"), "q": row["quantity"],
            "price": row["unit_price"], "amount": row["amount"], "reduced": row["bill_reduced"],
            "refunded": row["refunded"], "tx": refund_tx if row["refunded"] else None,
            "mode": refund_mode if row["refunded"] else None, "restocked": bool(restock and row.get("tracked")),
            "reason": reason, "key": key, "sid": actor["staff_id"], "sname": actor["staff_name"],
        })


def _split_money(rows, reduced, refunded):
    """Give each returned line its share of what came off the bill and what was handed back."""
    for row in rows:
        take = min(reduced, row["amount"])
        row["bill_reduced"] = take
        reduced -= take
        row["refunded"] = row["amount"] - take
    leftover = sum(r["refunded"] for r in rows) - refunded
    for row in reversed(rows):  # refund capped below the item value (sale discounts)
        if leftover <= 0:
            break
        cut = min(leftover, row["refunded"])
        row["refunded"] -= cut
        leftover -= cut


def _replay(vendor_id, key, *, booking_id=None, sale_id=None):
    if not key:
        return None
    rows = db.session.execute(text("""SELECT booking_extra_service_id AS line_id, menu_item_id, item_name AS name,
        quantity, unit_price, amount, bill_reduced, refunded, refund_mode, refund_transaction_id
        FROM meal_returns WHERE vendor_id=:v AND idempotency_key=:k
        AND booking_id IS NOT DISTINCT FROM :b AND meal_sale_id IS NOT DISTINCT FROM :s ORDER BY id"""),
        {"v": vendor_id, "k": key, "b": booking_id, "s": sale_id}).mappings().all()
    return [dict(r) for r in rows] or None


def _result(rows):
    return {
        "amount": sum(int(r["amount"]) for r in rows),
        "bill_reduced": sum(int(r["bill_reduced"]) for r in rows),
        "refunded": sum(int(r["refunded"]) for r in rows),
        "refund_mode": next((r.get("refund_mode") for r in rows if r.get("refund_mode")), None),
        "items": [{
            "booking_extra_service_id": r.get("line_id"), "menu_item_id": r.get("menu_item_id"),
            "name": r.get("name"), "quantity": int(r["quantity"]), "unit_price": float(r["unit_price"] or 0),
            "amount": int(r["amount"]), "bill_reduced": int(r["bill_reduced"]), "refunded": int(r["refunded"]),
        } for r in rows],
    }


# ------------------------------------------------------------------ session bills

def booking_summary(booking_id):
    """Same figures as booking_controller.compute_booking_financial_summary."""
    rows = db.session.execute(text("""SELECT amount, total_with_tax, settlement_status FROM transactions
        WHERE booking_id=:b"""), {"b": booking_id}).mappings().all()
    def line(r):
        twt = float(r["total_with_tax"] or 0)
        return twt if twt > 0 else float(r["amount"] or 0)
    charged = sum(line(r) for r in rows)
    paid = sum(line(r) for r in rows if str(r["settlement_status"] or "").lower() in {"completed", "done", "settled", "paid"})
    return {"total_charged": round(charged, 2), "amount_paid": round(paid, 2),
            "amount_due": round(max(charged - paid, 0.0), 2)}


def _reduce_pending(booking_id, amount):
    """Take up to `amount` rupees off pending meal charges. Returns what was taken."""
    rows = db.session.execute(text(
        """SELECT id, amount, original_amount, meals_amount, taxable_amount,
        cgst_amount, sgst_amount, igst_amount, total_with_tax FROM transactions
        WHERE booking_id=:b AND COALESCE(meals_amount, 0) > 0 AND COALESCE(amount, 0) > 0
        AND (settlement_status IS NULL OR lower(settlement_status) IN ('pending', 'unpaid', 'due'))
        AND lower(COALESCE(payment_use_case, '')) <> 'monthly_credit'
        ORDER BY id DESC FOR UPDATE"""), {"b": booking_id}).mappings().all()
    left = Decimal(amount)
    taken = Decimal(0)
    for row in rows:
        if left <= 0:
            break
        old = Decimal(str(row["amount"]))
        cut = min(left, Decimal(str(row["meals_amount"])), old)
        if cut <= 0:
            continue
        new = old - cut
        ratio = (new / old) if old > 0 else Decimal(0)
        def scaled(col):
            return float(round(Decimal(str(row[col] or 0)) * ratio, 2))
        db.session.execute(text("""UPDATE transactions SET amount=:amount,
            original_amount=GREATEST(COALESCE(original_amount, 0) - :cut, 0),
            meals_amount=GREATEST(COALESCE(meals_amount, 0) - :cut, 0),
            taxable_amount=:taxable, cgst_amount=:cgst, sgst_amount=:sgst, igst_amount=:igst,
            total_with_tax=:twt, updated_at=:now WHERE id=:id"""), {
            "amount": float(new), "cut": float(cut), "taxable": scaled("taxable_amount"),
            "cgst": scaled("cgst_amount"), "sgst": scaled("sgst_amount"), "igst": scaled("igst_amount"),
            "twt": scaled("total_with_tax"), "now": _now(), "id": row["id"],
        })
        left -= cut
        taken += cut
    return int(taken)


def return_booking_meals(vendor_id, booking_id, data):
    wanted, mode, reason, restock, key = _parse(data)
    booking = db.session.execute(text("""SELECT b.id, b.user_id, b.slot_id, b.game_id, ag.vendor_id
        FROM bookings b JOIN available_games ag ON ag.id=b.game_id WHERE b.id=:b FOR UPDATE OF b"""),
        {"b": booking_id}).mappings().first()
    if not booking:
        raise ReturnError("Booking not found.", 404)
    if int(booking["vendor_id"]) != int(vendor_id):
        raise ReturnError("Booking belongs to another cafe.", 403)
    done = _replay(vendor_id, key, booking_id=booking_id)
    if done:
        return booking, done, False

    lines = db.session.execute(text("""SELECT e.id, e.menu_item_id, e.quantity, e.unit_price,
        COALESCE(e.returned_quantity, 0) AS returned_quantity, m.name, m.stock_quantity
        FROM booking_extra_services e LEFT JOIN extra_service_menus m ON m.id=e.menu_item_id
        WHERE e.booking_id=:b ORDER BY e.id DESC FOR UPDATE OF e"""), {"b": booking_id}).mappings().all()
    left = OrderedDict((int(l["id"]), int(l["quantity"] or 0)) for l in lines)
    by_id = {int(l["id"]): l for l in lines}
    picked = OrderedDict()  # line id -> qty
    for want in wanted:
        if want["line_id"] is not None:
            line = by_id.get(want["line_id"])
            if not line:
                raise ReturnError("That item is not on this session's bill. Refresh and try again.", 409)
            candidates = [want["line_id"]]
        else:
            candidates = [i for i, l in by_id.items() if l["menu_item_id"] == want["menu_item_id"]]
            if not candidates:
                raise ReturnError("That item is not on this session's bill. Refresh and try again.", 409)
        need = want["quantity"]
        available = sum(left[i] for i in candidates)
        if need > available:
            name = by_id[candidates[0]]["name"] or "this item"
            raise ReturnError(f"Only {available} {name} left to return.", 409)
        for i in candidates:
            take = min(need, left[i])
            if take:
                left[i] -= take
                picked[i] = picked.get(i, 0) + take
                need -= take
            if not need:
                break

    rows, restock_qty = [], {}
    for line_id, qty in picked.items():
        line = by_id[line_id]
        price = Decimal(str(line["unit_price"] or 0))
        remaining = int(line["quantity"]) - qty
        db.session.execute(text("""UPDATE booking_extra_services SET quantity=:q, total_price=:total,
            returned_quantity=COALESCE(returned_quantity, 0) + :r WHERE id=:id"""),
            {"q": remaining, "total": float(price * remaining), "r": qty, "id": line_id})
        tracked = line["stock_quantity"] is not None
        if restock and tracked:
            restock_qty[line["menu_item_id"]] = restock_qty.get(line["menu_item_id"], 0) + qty
        rows.append({"line_id": line_id, "menu_item_id": line["menu_item_id"], "name": line["name"],
                     "quantity": qty, "unit_price": float(price), "amount": whole_rupees(price * qty),
                     "tracked": tracked})
    _restock(restock_qty)

    total = sum(r["amount"] for r in rows)
    reduced = _reduce_pending(booking_id, total)
    refunded = total - reduced
    refund_tx = None
    if refunded > 0:
        if mode is None:
            last = db.session.execute(text("""SELECT lower(mode_of_payment) FROM transactions WHERE booking_id=:b
                AND amount > 0 AND lower(COALESCE(settlement_status, '')) IN ('completed', 'done', 'settled', 'paid')
                ORDER BY id DESC LIMIT 1"""), {"b": booking_id}).scalar()
            mode = last if last in REFUND_MODES else "cash"
        user_name = db.session.execute(text("SELECT user_name FROM transactions WHERE booking_id=:b ORDER BY id LIMIT 1"),
                                       {"b": booking_id}).scalar()
        refund_tx = _refund_row(vendor_id, booking_id=booking_id, user_id=booking["user_id"], user_name=user_name,
                                amount=refunded, mode=mode, reference=f"meal-return:booking:{booking_id}")
    _split_money(rows, reduced, refunded)
    for row in rows:
        row["refund_mode"] = mode if row["refunded"] else None
    _log(vendor_id, rows, booking_id=booking_id, refund_tx=refund_tx, refund_mode=mode,
         restock=restock, reason=reason, key=key)
    return booking, rows, True


def _emit_booking(vendor_id, booking, result):
    socketio = current_app.extensions.get("socketio")
    if not socketio:
        return
    room = f"vendor_{int(vendor_id)}"
    returned = {"vendorId": int(vendor_id), "bookingId": int(booking["id"]), "event": "meals_returned",
                "amount": result["amount"], "bill_reduced": result["bill_reduced"], "refunded": result["refunded"],
                "items": [{"menu_item_id": i["menu_item_id"], "name": i["name"], "quantity": i["quantity"]}
                          for i in result["items"]]}
    # Same keys as the 'meals_added' booking_payment_update the dashboard already listens to.
    status = "completed" if result["refunded"] and not result["bill_reduced"] else "pending"
    payment = {
        "vendorId": int(vendor_id), "bookingId": int(booking["id"]),
        "slotId": int(booking["slot_id"]) if booking.get("slot_id") else None,
        "userId": int(booking["user_id"]) if booking.get("user_id") else None,
        "username": None, "game_id": int(booking["game_id"]) if booking.get("game_id") else None,
        "date": datetime.now(IST).date().isoformat(), "event": "meals_returned",
        "settle_on_release": status == "pending", "payment_use_case": "pay_at_cafe" if status == "pending" else RETURN_TYPE,
        "settlement_status": status, "amount_added": -float(result["amount"]),
    }
    for event, payload in (("booking_meal_returned", returned), ("booking_payment_update", payment)):
        try:
            socketio.emit(event, payload, to=room)
        except Exception:
            current_app.logger.warning("meal return: socket emit %s failed for vendor %s", event, vendor_id)


@meal_returns.post("/vendor/<int:vendor_id>/bookings/<int:booking_id>/meals/return")
@require_vendor_permission("booking.manage")
def post_booking_return(vendor_id, booking_id):
    data = request.get_json(silent=True) or {}
    try:
        booking, rows, created = return_booking_meals(vendor_id, booking_id, data)
        db.session.commit()
    except ReturnError as error:
        return _fail(error)
    result = _result(rows)
    if created:
        _emit_booking(vendor_id, booking, result)
    return jsonify(success=True, booking_id=booking_id, replayed=not created, **result,
                   payment_status=booking_summary(booking_id)), 201 if created else 200


@meal_returns.get("/vendor/<int:vendor_id>/bookings/<int:booking_id>/meals/returns")
@require_vendor_permission("booking.manage")
def list_booking_returns(vendor_id, booking_id):
    rows = db.session.execute(text("""SELECT r.id, r.booking_extra_service_id, r.menu_item_id, r.item_name,
        r.quantity, r.amount, r.bill_reduced, r.refunded, r.refund_mode, r.reason, r.staff_name, r.created_at
        FROM meal_returns r WHERE r.vendor_id=:v AND r.booking_id=:b ORDER BY r.id DESC"""),
        {"v": vendor_id, "b": booking_id}).mappings().all()
    return jsonify(success=True, returns=[{**dict(r), "created_at": r["created_at"].isoformat() if r["created_at"] else None}
                                          for r in rows])


# ------------------------------------------------------------------ food & drinks only sales

def return_sale_items(vendor_id, sale_id, data):
    wanted, mode, reason, restock, key = _parse(data, sale=True)
    sale = db.session.execute(text("""SELECT id, vendor_id, transaction_id, user_id, customer_name, items, total,
        mode_of_payment FROM desk_meal_sales WHERE id=:s FOR UPDATE"""), {"s": sale_id}).mappings().first()
    if not sale or int(sale["vendor_id"]) != int(vendor_id):
        raise ReturnError("Sale not found.", 404)
    done = _replay(vendor_id, key, sale_id=sale_id)
    if done:
        return sale, done, False
    before = sale_returns([sale_id]).get(int(sale_id), {"returned": {}, "refunded": 0})
    sold = {}
    for item in sale["items"] or []:
        entry = sold.setdefault(int(item["menu_item_id"]), {"name": item.get("name"), "quantity": 0,
                                                           "unit_price": Decimal(str(item.get("unit_price") or 0))})
        entry["quantity"] += int(item.get("quantity") or 0)
    asked = OrderedDict()
    for want in wanted:
        asked[want["menu_item_id"]] = asked.get(want["menu_item_id"], 0) + want["quantity"]
    menu = {int(r["id"]): r for r in db.session.execute(text(
        "SELECT id, stock_quantity FROM extra_service_menus WHERE id = ANY(:ids)"), {"ids": list(asked)}).mappings()}
    rows, restock_qty = [], {}
    for item_id, qty in asked.items():
        if item_id not in sold:
            raise ReturnError("That item is not on this sale. Refresh and try again.", 409)
        left = sold[item_id]["quantity"] - before["returned"].get(str(item_id), 0)
        if qty > left:
            raise ReturnError(f"Only {left} {sold[item_id]['name'] or 'of this item'} left to return.", 409)
        tracked = item_id in menu and menu[item_id]["stock_quantity"] is not None
        if restock and tracked:
            restock_qty[item_id] = qty
        price = sold[item_id]["unit_price"]
        rows.append({"line_id": None, "menu_item_id": item_id, "name": sold[item_id]["name"], "quantity": qty,
                     "unit_price": float(price), "amount": whole_rupees(price * qty), "tracked": tracked})
    _restock(restock_qty)
    # Never hand back more than was collected (a sale discount lowers what can be refunded).
    refundable = max(int(sale["total"]) - int(before["refunded"]), 0)
    refunded = min(sum(r["amount"] for r in rows), refundable)
    mode = mode or (sale["mode_of_payment"] if sale["mode_of_payment"] in REFUND_MODES else "cash")
    refund_tx = None
    if refunded > 0:
        refund_tx = _refund_row(vendor_id, booking_id=None, user_id=sale["user_id"], user_name=sale["customer_name"],
                                amount=refunded, mode=mode, reference=f"meal-return:sale:{sale_id}")
    _split_money(rows, 0, refunded)
    for row in rows:
        row["refund_mode"] = mode if row["refunded"] else None
    _log(vendor_id, rows, sale_id=sale_id, refund_tx=refund_tx, refund_mode=mode, restock=restock,
         reason=reason, key=key)
    return sale, rows, True


@meal_returns.post("/vendor/<int:vendor_id>/meal-sales/<int:sale_id>/return")
@require_vendor_permission("booking.manage")
def post_sale_return(vendor_id, sale_id):
    data = request.get_json(silent=True) or {}
    try:
        sale, rows, created = return_sale_items(vendor_id, sale_id, data)
        db.session.commit()
    except ReturnError as error:
        return _fail(error)
    result = _result(rows)
    if created:
        socketio = current_app.extensions.get("socketio")
        if socketio:
            payload = {"vendorId": int(vendor_id), "event": "meal_sale_returned", "sale_id": int(sale_id),
                       "transaction_id": int(sale["transaction_id"]), "amount": -result["refunded"]}
            try:
                socketio.emit("desk_meal_sale", payload, to=f"vendor_{int(vendor_id)}")
            except Exception:
                current_app.logger.warning("meal sale return: socket emit failed for vendor %s", vendor_id)
    totals = sale_returns([sale_id]).get(int(sale_id), {"returned": {}, "refunded": 0})
    return jsonify(success=True, sale_id=sale_id, replayed=not created, **result,
                   sale_returned=totals["returned"], sale_refunded=totals["refunded"]), 201 if created else 200
