"""Super admin > Refunds: booking refunds that someone still has to send, across all cafes.

Discarding a booking with "original payment" (see cancel_bookings_with_refund) saves negative
``transactions`` rows marked pending. Refunds are sent by hand, so a row stays pending until a
person says it was sent, with the bank or Razorpay reference. Only its status and reference
change here: the amount already counts in the cafe's settlement from the day it was created.
Nothing here moves money, and nothing here commits.
"""
from sqlalchemy import text

from db.extensions import db
from services.admin_bookings import AdminBookingError, _in, record

PAGE_SIZE = 25
WAITING = ("pending", "unpaid", "due")
SENT = "processed"
# Same rule as settlement_math.collected_by in hfg-dashboard: who holds the gamer's money.
HASH_USES = ("payment_gateway", "hash_wallet", "hash_global_pass")
CAFE_USES = ("cash", "upi", "card", "pay_at_cafe", "monthly_credit", "cafe_wallet", "cafe_specific_pass", "free")
HASH_MODES = ("payment_gateway", "gateway", "online", "hash_wallet")
HOLDER = f"""CASE WHEN lower(COALESCE(t.payment_use_case,'')) IN ({_in(HASH_USES)}) THEN 'hash'
    WHEN lower(COALESCE(t.payment_use_case,'')) IN ({_in(CAFE_USES)}) THEN 'cafe'
    WHEN lower(COALESCE(t.mode_of_payment,'')) IN ({_in(HASH_MODES)}) THEN 'hash' ELSE 'cafe' END"""
IS_WAITING = f"lower(COALESCE(t.settlement_status,'')) IN ({_in(WAITING)})"
SENT_ACTION, REOPENED_ACTION = "hash_admin.refund_sent", "hash_admin.refund_reopened"


def list_refunds(status="pending", holder="hash", search="", page=1):
    from utils.demo_mode import not_demo_sql
    if status not in ("pending", "sent") or holder not in ("hash", "cafe"):
        raise AdminBookingError("Unknown refund list.", 400, "invalid")
    params = {"holder": holder}
    where = ["t.booking_type='refund'", "t.amount<0", "t.booking_id IS NOT NULL", not_demo_sql("t.vendor_id")]
    search = str(search or "").strip().lstrip("#")[:80]
    if search:
        params.update(like="%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", exact=search)
        where.append("""(t.booking_id::text=:exact OR t.reference_id=:exact OR u.name ILIKE :like OR v.cafe_name ILIKE :like
            OR EXISTS (SELECT 1 FROM contact_info c WHERE c.parent_id=t.user_id AND c.parent_type='user' AND (c.phone ILIKE :like OR c.email ILIKE :like)))""")
    source = f"FROM transactions t JOIN vendors v ON v.id=t.vendor_id LEFT JOIN users u ON u.id=t.user_id WHERE {' AND '.join(where)}"
    counts = {"hash": {"count": 0, "amount": 0.0}, "cafe": {"count": 0, "amount": 0.0}}
    for who, count, amount in db.session.execute(text(f"SELECT {HOLDER},count(*),-sum(t.amount) {source} AND {IS_WAITING} GROUP BY 1"), params):
        counts[who] = {"count": count, "amount": round(float(amount), 2)}
    chosen = f"{source} AND {HOLDER}=:holder AND {'' if status == 'pending' else 'NOT '}{IS_WAITING}"
    total = db.session.execute(text(f"SELECT count(*) {chosen}"), params).scalar()
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    # The refund row's name ends in the ID of the payment it gives back ("Asha REFUND-123").
    rows = db.session.execute(text(f"""SELECT t.id,t.booking_id,t.vendor_id,v.cafe_name,-t.amount AS amount,t.mode_of_payment,t.payment_use_case,
            t.reference_id,t.created_at,t.updated_at,t.initiated_by_staff_name,t.source_channel,u.name,
            (SELECT c.phone FROM contact_info c WHERE c.parent_id=t.user_id AND c.parent_type='user' ORDER BY c.id LIMIT 1) AS phone,
            (SELECT c.email FROM contact_info c WHERE c.parent_id=t.user_id AND c.parent_type='user' ORDER BY c.id LIMIT 1) AS email,
            (SELECT p.reference_id FROM transactions p WHERE p.booking_id=t.booking_id AND p.amount>0
                AND p.id::text=substring(t.user_name from '-([0-9]+)$')) AS payment_id
        {chosen} ORDER BY {'t.created_at,t.id' if status == 'pending' else 't.updated_at DESC,t.id DESC'}
        LIMIT {PAGE_SIZE} OFFSET :off"""), {**params, "off": (page - 1) * PAGE_SIZE}).mappings().all()
    from services.booking_details import payment_label
    utc = lambda at: at.isoformat() + "Z" if at else None  # stored as naive UTC
    return {"refunds": [{
        "id": r["id"], "booking_id": r["booking_id"], "vendor_id": r["vendor_id"], "cafe_name": r["cafe_name"],
        "amount": round(float(r["amount"]), 2), "method_label": payment_label(r["payment_use_case"], r["mode_of_payment"]),
        "customer": {"name": r["name"] or "Unknown", "phone": r["phone"], "email": r["email"]},
        "payment_id": r["payment_id"] if str(r["payment_id"] or "").startswith("pay_") else None,
        "created_at": utc(r["created_at"]), "created_by": r["initiated_by_staff_name"] or ("Gamer" if r["source_channel"] == "app" else None),
        "reference": r["reference_id"] if status == "sent" else None, "sent_at": utc(r["updated_at"]) if status == "sent" else None,
    } for r in rows], "counts": counts, "status": status, "holder": holder, "page": page, "pages": pages, "total": total, "per_page": PAGE_SIZE}


def _locked(refund_id):
    row = db.session.execute(text(f"""SELECT t.id,t.vendor_id,t.booking_id,t.amount,t.reference_id,{IS_WAITING} AS waiting
        FROM transactions t WHERE t.id=:id AND t.booking_type='refund' AND t.amount<0 AND t.booking_id IS NOT NULL FOR UPDATE"""),
        {"id": int(refund_id)}).mappings().first()
    if not row:
        raise AdminBookingError("Refund not found. Refresh the list.", 404, "not_found")
    return row


def _save(row, actor, action, status, reference, details):
    db.session.execute(text("""UPDATE transactions SET settlement_status=:s,reference_id=:r,updated_at=now() AT TIME ZONE 'UTC'
        WHERE id=:id"""), {"s": status, "r": reference, "id": row["id"]})
    record(row["vendor_id"], actor, action, {"transaction_id": row["id"], "booking_id": row["booking_id"],
                                             "amount": round(-float(row["amount"]), 2), **details})


def mark_sent(refund_id, reference, actor):
    row = _locked(refund_id)
    if not row["waiting"]:
        if row["reference_id"] == reference:
            return  # the same request again
        raise AdminBookingError("This refund is already marked as sent.", 409, "already_sent")
    _save(row, actor, SENT_ACTION, SENT, reference, {"reference": reference})


def reopen(refund_id, reason, actor):
    """Undo a wrong "sent". Refunds the system completed itself (wallets) have no reference and stay closed."""
    row = _locked(refund_id)
    if row["waiting"] or not row["reference_id"]:
        raise AdminBookingError("Only a refund that was marked as sent by hand can go back to pending.", 409, "not_sent")
    _save(row, actor, REOPENED_ACTION, "pending", None, {"reference": row["reference_id"], "reason": reason})
