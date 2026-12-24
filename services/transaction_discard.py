"""Transactions > discard: the owner takes a wrong, duplicate or test bill out of the books.

The bill's ``transactions`` rows are deleted, so every report, shift total, settlement and
analytics query leaves them out without knowing about discards. A full copy of each row,
with who did it and why, stays in ``cafe_activity_audit``, which the database never lets
anyone change or delete.

Nothing here commits. Amounts are handled in paise.
"""
import json
from datetime import datetime, timedelta

from sqlalchemy import text

from db.extensions import db
from services import desk_payments as payments
from services.desk_payments import PaymentError, SPLIT, line_paise, mode_of

AUDIT_ACTION = "payment.discarded"
IST = timedelta(hours=5, minutes=30)
# Tables that point at a transaction for something still in force, and what to tell the owner.
IN_USE = {
    "gamer_memberships": "This payment is for a membership, so it can't be discarded.",
    "pass_purchases": "This payment is for a pass bought through Hash, so it can't be discarded.",
    "payment_transaction_mappings": "This was paid online through Hash, so it can't be discarded.",
    "time_wallet_ledgers": "This payment moved play time in a gamer's wallet, so it can't be discarded.",
}


def _bill(vendor_id, ids):
    """(every row of the booking or food sale the ids belong to, the food sale ids)."""
    rows, sales = _whole_bill(vendor_id, ids)
    # A sale and the money handed back on it are separate rows of one bill, so compare only now.
    if not {int(i) for i in ids} <= {r["id"] for r in rows}:
        raise PaymentError("Discard one booking or sale at a time.")
    return rows, sales


def _whole_bill(vendor_id, ids):
    ids = sorted({int(i) for i in ids})
    chosen = payments._load("vendor_id=:v AND id = ANY(:ids)", v=int(vendor_id), ids=ids)
    if not chosen or len(chosen) != len(ids):
        raise PaymentError("Transaction not found for this cafe. Refresh Transactions.", 404)
    if chosen[0]["booking_id"]:
        return payments._load("vendor_id=:v AND booking_id=:b", v=int(vendor_id), b=chosen[0]["booking_id"]), []
    roots = {int(payments._root(chosen[0])[len(SPLIT):])}
    sales = []
    if payments._table("desk_meal_sales"):
        returned = payments._table("meal_returns")
        sales = [tuple(r) for r in db.session.execute(text(
            "SELECT s.id, s.transaction_id FROM desk_meal_sales s WHERE s.vendor_id=:v AND (s.transaction_id = ANY(:t)"
            + (" OR s.id IN (SELECT meal_sale_id FROM meal_returns WHERE refund_transaction_id = ANY(:t))" if returned else "") + ")"),
            {"v": int(vendor_id), "t": list(roots)})]
        roots |= {tx for _, tx in sales}
        if sales and returned:  # money handed back on the sale goes with it
            roots |= {r[0] for r in db.session.execute(text("""SELECT refund_transaction_id FROM meal_returns
                WHERE meal_sale_id = ANY(:s) AND refund_transaction_id IS NOT NULL"""), {"s": [s for s, _ in sales]})}
    rows = payments._load("vendor_id=:v AND booking_id IS NULL AND (id = ANY(:ids) OR reference_id = ANY(:refs))",
                          v=int(vendor_id), ids=list(roots), refs=[f"{SPLIT}{i}" for i in roots])
    return rows, [s for s, _ in sales]


def _still_open(vendor_id, booking_id):
    """The booking is being played or still to come, so the desk needs its payment."""
    status = db.session.execute(text("SELECT status FROM bookings WHERE id=:b"), {"b": booking_id}).scalar()
    if str(status or "").lower() in ("cancelled", "canceled", "rejected", "no_show", "discarded"):
        return False
    table = f"vendor_{int(vendor_id)}_dashboard"
    if not payments._table(table):
        return False
    today = (datetime.utcnow() + IST).date()
    return any(str(state or "").lower() == "current" or (str(state or "").lower() == "upcoming" and day and day >= today)
               for state, day in db.session.execute(text(f"SELECT book_status, date FROM {table} WHERE book_id=:b"), {"b": booking_id}))


def _credit_charges(vendor_id, rows):
    if not payments._table("monthly_credit_ledgers"):
        return []
    # Ending a session on credit writes one charge for the booking, linked only by its wording.
    return [dict(r) for r in db.session.execute(text("""SELECT l.account_id, l.entry_type, l.amount, l.source_channel
        FROM monthly_credit_ledgers l JOIN monthly_credit_accounts a ON a.id=l.account_id WHERE a.vendor_id=:v AND (l.transaction_id = ANY(:t)
        OR (l.transaction_id IS NULL AND l.entry_type='charge' AND l.description ~ :settled))"""), {
        "v": int(vendor_id), "t": [r["id"] for r in rows],
        "settled": f"^Pending session settlement #{int(rows[0]['booking_id'] or 0)}([^0-9]|$)"}).mappings()]


def _blocked(vendor_id, rows):
    """Why this bill can't be discarded, or None."""
    ids = [r["id"] for r in rows]
    for table, why in IN_USE.items():
        if payments._table(table) and db.session.execute(text(f"SELECT 1 FROM {table} WHERE transaction_id = ANY(:t) LIMIT 1"), {"t": ids}).scalar():
            return why
    if any(str(r["booking_type"] or "").lower() == "monthly_credit_settlement" for r in rows):
        return "This paid off a credit balance. Correct the balance in Gamer credit instead."
    desk = payments.DESK_MODES + ("pay_at_cafe", "")
    for row in rows:
        if str(row["source_channel"] or "") == "excel_import":
            continue
        use = str(row["payment_use_case"] or "").strip().lower()
        if payments.CREDIT in (mode_of(row), use):
            continue
        if mode_of(row) not in desk or use not in desk:
            return "Part of this bill was paid online, by wallet or with a pass, so it can't be discarded. Cancel or refund the booking instead."
    booking_id = rows[0]["booking_id"]
    if booking_id and _still_open(vendor_id, booking_id):
        return "This booking is not over yet. End the session or cancel the booking first, then discard it."
    on_credit = [r for r in rows if payments.CREDIT in (mode_of(r), str(r["payment_use_case"] or "").strip().lower())]
    charges = _credit_charges(vendor_id, rows)
    if on_credit or charges:
        owed = sum(float(c["amount"] or 0) for c in charges)
        balances = [float(b or 0) for (b,) in db.session.execute(text(
            "SELECT outstanding_amount FROM monthly_credit_accounts WHERE id = ANY(:a) FOR UPDATE"),
            {"a": sorted({c["account_id"] for c in charges})})] if charges else []
        # The charge is written with or without the added tax, so it may match either figure.
        put_on = (sum(float(r["amount"] or 0) for r in on_credit), sum(line_paise(r) for r in on_credit) / 100)
        if not charges or min(abs(owed - x) for x in put_on) > 1 or len(balances) != 1 or any(c["entry_type"] != "charge" for c in charges) or owed - balances[0] > 0.01:
            return "This was put on credit and has since been paid back or corrected, so it can't be discarded. Correct the balance in Gamer credit instead."
    return None


def _view(vendor_id, rows, blocked):
    notes = []
    back = -sum(line_paise(r) for r in rows if str(r["booking_type"] or "").lower() == "meal_return")
    if back > 0:
        # Without this a fully returned sale reads as ₹0 for no visible reason.
        notes.append(f"{payments.rupees(sum(line_paise(r) for r in rows) + back)} was charged and {payments.rupees(back)} handed back "
                     "for returned food. Both entries are removed together.")
    credit = sum(float(c["amount"] or 0) for c in _credit_charges(vendor_id, rows))
    if credit:
        notes.append(f"{payments.rupees(int(round(credit * 100)))} will also come off this customer's credit balance.")
    if any(float(r["meals_amount"] or 0) > 0 or str(r["booking_type"] or "").lower() == "meals_only" for r in rows):
        notes.append("Food stock is not put back. Add it in the menu if the items were not sold.")
    if payments._shift_closed(vendor_id, rows):
        notes.append("The shift that took this payment is already closed. Reports will change, but its saved cash count will not.")
    return {
        "transaction_ids": [r["id"] for r in rows], "booking_id": rows[0]["booking_id"], "customer": rows[0]["user_name"],
        "amount": sum(line_paise(r) for r in rows) / 100, "blocked": blocked, "notes": [] if blocked else notes,
    }


def preview(vendor_id, ids):
    rows, _ = _bill(vendor_id, ids)
    return _view(vendor_id, rows, _blocked(vendor_id, rows))


def _take_off_credit(vendor_id, rows, actor, reason):
    charges = _credit_charges(vendor_id, rows)
    if not charges:
        return
    amount, account = round(sum(float(c["amount"] or 0) for c in charges), 2), charges[0]["account_id"]
    today = (datetime.utcnow() + IST).date()
    db.session.execute(text("""UPDATE monthly_credit_accounts SET updated_at=:now,
        outstanding_amount=GREATEST(0, round((outstanding_amount - :x)::numeric, 2)) WHERE id=:a"""), {"x": amount, "a": account, "now": datetime.utcnow()})
    db.session.execute(text("""INSERT INTO monthly_credit_ledgers(account_id, entry_type, amount, description, booked_date, due_date,
        source_channel, staff_id, staff_name, created_at) VALUES (:a, 'adjustment', :x, :d, :day, :day, :src, :sid, :sn, :now)"""), {
        "a": account, "x": -amount, "d": f"Discarded by owner: {reason}"[:255], "day": today, "src": charges[0]["source_channel"] or "dashboard",
        "sid": str(actor["staff_id"])[:100], "sn": actor["staff_name"], "now": datetime.utcnow()})


def discard(vendor_id, ids, reason, expected, actor):
    """Take the whole bill out of the books. ``expected``: the total the owner was shown, in paise."""
    if not payments._table("cafe_activity_audit"):
        raise PaymentError("Discarding needs the cafe activity log. Ask Hash support to set it up.", 503)
    payments._lock(vendor_id)
    rows, sales = _bill(vendor_id, ids)
    blocked = _blocked(vendor_id, rows)
    if blocked:
        raise PaymentError(blocked, 409)
    total = sum(line_paise(r) for r in rows)
    if expected != total:
        raise PaymentError("This bill changed on another screen. Close it, check the new figures and try again.", 409)
    view = _view(vendor_id, rows, None)
    params = {"t": view["transaction_ids"], "s": sales}
    copy = lambda table, where: db.session.execute(text(  # noqa: E731
        f"SELECT COALESCE(json_agg(row_to_json(x) ORDER BY x.id), '[]'::json) FROM {table} x WHERE {where}"), params).scalar()
    kept = {"transactions": copy("transactions", "id = ANY(:t)")}
    if sales:
        if payments._table("meal_returns"):
            kept["meal_returns"] = copy("meal_returns", "meal_sale_id = ANY(:s)")
            db.session.execute(text("DELETE FROM meal_returns WHERE meal_sale_id = ANY(:s)"), params)
        kept["desk_meal_sales"] = copy("desk_meal_sales", "id = ANY(:s)")
        db.session.execute(text("DELETE FROM desk_meal_sales WHERE id = ANY(:s)"), params)
    elif payments._table("meal_returns"):
        db.session.execute(text("UPDATE meal_returns SET refund_transaction_id=NULL WHERE refund_transaction_id = ANY(:t)"), params)
    _take_off_credit(vendor_id, rows, actor, reason)
    if payments._table("monthly_credit_ledgers"):
        db.session.execute(text("UPDATE monthly_credit_ledgers SET transaction_id=NULL WHERE transaction_id = ANY(:t)"), params)
    db.session.execute(text("DELETE FROM transactions WHERE id = ANY(:t)"), params)
    db.session.execute(text("""INSERT INTO cafe_activity_audit(vendor_id, actor_id, actor_name, action, details, created_at)
        VALUES (:v, :aid, :an, :a, CAST(:d AS json), :now)"""), {
        "v": int(vendor_id), "aid": str(actor["staff_id"])[:80], "an": actor["staff_name"][:120], "a": AUDIT_ACTION, "now": datetime.utcnow(),
        "d": json.dumps({"booking_id": view["booking_id"], "customer": view["customer"], "amount": total,
                         "date": str(rows[0]["booking_date"]), "reason": reason, "rows": kept})})
    db.session.expire_all()
    return view


def _entry(record):
    """One discarded bill, from the copy saved with it."""
    details = record["details"] or {}
    kept = details.get("rows") or {}
    rows = kept.get("transactions") or []
    first = min(rows, key=lambda r: (str(r.get("booking_date") or ""), str(r.get("booking_time") or "")), default={})
    taken = f"{first['booking_date']}T{str(first.get('booking_time') or '00:00:00')[:8]}" if first.get("booking_date") else None
    if taken:  # stored in UTC, except imported history, which is on the cafe's clock
        taken += "+05:30" if first.get("source_channel") == "excel_import" else "Z"
    return {
        "id": record["id"], "discarded_at": record["created_at"].isoformat() + "Z", "discarded_by": record["actor_name"],
        "reason": details.get("reason"), "booking_id": details.get("booking_id"), "customer": details.get("customer"),
        "amount": (details.get("amount") or 0) / 100, "taken_at": taken,
        "staff": next((r["initiated_by_staff_name"] for r in rows if r.get("initiated_by_staff_name")), None),
        "items": [{"name": i.get("name"), "quantity": i.get("quantity")} for sale in kept.get("desk_meal_sales") or []
                  for i in sale.get("items") or [] if isinstance(i, dict)],
        "charges": [{
            "id": r["id"], "type": r.get("booking_type"), "amount": line_paise({"total_with_tax": r.get("total_with_tax"), "amount": r.get("amount")}) / 100,
            "mode": r.get("mode_of_payment"), "use_case": r.get("payment_use_case"), "status": r.get("settlement_status"),
            "source": r.get("source_channel"), "part": str(r.get("reference_id") or "").startswith(SPLIT)} for r in rows],
    }


def discarded(vendor_id, search="", page=1, size=50):
    """Every bill the owner discarded, newest first."""
    if not payments._table("cafe_activity_audit"):
        return {"items": [], "total": 0, "total_amount": 0, "page": 1, "page_size": size}
    where, params = "vendor_id=:v AND action=:a", {"v": int(vendor_id), "a": AUDIT_ACTION}
    if search:
        params["q"] = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += """ AND (details->>'customer' ILIKE :q OR details->>'reason' ILIKE :q OR details->>'booking_id' ILIKE :q
            OR actor_name ILIKE :q)"""
    total, amount = db.session.execute(text(
        f"SELECT count(*), COALESCE(sum((details->>'amount')::numeric), 0) FROM cafe_activity_audit WHERE {where}"), params).first()
    records = db.session.execute(text(f"""SELECT id, actor_name, created_at, details FROM cafe_activity_audit WHERE {where}
        ORDER BY created_at DESC, id DESC LIMIT :n OFFSET :o"""), {**params, "n": size, "o": (page - 1) * size}).mappings().all()
    return {"items": [_entry(r) for r in records], "total": total, "total_amount": float(amount) / 100, "page": page, "page_size": size}
