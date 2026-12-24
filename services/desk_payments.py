"""Split a desk payment across cash, UPI and card, and correct one after it was saved.

A payment is one or more ``transactions`` rows. When it is paid in more than one way,
each way gets its own row: the first keeps the original row, the others are copies with
``reference_id='split:<original id>'``. Every rupee, tax and fee figure is shared between
them, so shift cash, settlement and sales reports stay right without knowing about splits.

Nothing here commits. Amounts are handled in paise.
"""
import json
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import bindparam, text

from db.extensions import db

DESK_MODES = ("cash", "upi", "card")
CREDIT = "monthly_credit"
LABELS = {"cash": "Cash", "upi": "UPI", "card": "Card", CREDIT: "Credit", "pay_at_cafe": "Pay at cafe"}
PAID = ("completed", "done", "settled", "paid")
DISCOUNT_TYPE = "settlement_waive_off"
SPLIT = "split:"
AUDIT_ACTION = "payment.edited"
# Money given back or written off, not a payment the desk took.
NOT_A_PAYMENT = ("refund", "credit", "meal_return", "no_show_refund", "no_show_writeoff", "cancellation_fee",
                 "early_release_refund", "early_release_credit")
MONEY = ("amount", "original_amount", "discounted_amount", "base_amount", "meals_amount", "controller_amount",
         "waive_off_amount", "app_fee_amount", "taxable_amount", "cgst_amount", "sgst_amount", "igst_amount",
         "total_with_tax")
COPIED = ("booking_id", "vendor_id", "user_id", "booked_date", "booking_date", "booking_time", "user_name",
          "booking_type", "source_channel", "initiated_by_staff_id", "initiated_by_staff_name",
          "initiated_by_staff_role", "gst_rate", "created_at")
SELECT = f"SELECT id, reference_id, mode_of_payment, payment_use_case, settlement_status, {', '.join(COPIED + MONEY)} FROM transactions"


class PaymentError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


# ------------------------------------------------------------------ reading what staff typed

def to_paise(value):
    try:
        amount = Decimal(str(value)) * 100
    except (InvalidOperation, TypeError):
        raise PaymentError("Enter a valid amount.")
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise PaymentError("Enter a valid amount.")
    return int(amount)


def parse_parts(raw, allow_credit=False):
    """[{mode, amount}] -> {mode: paise}, without empty lines. None when nothing was sent."""
    if raw in (None, []):
        return None
    if not isinstance(raw, list):
        raise PaymentError("Enter how much was paid each way.")
    allowed = DESK_MODES + ((CREDIT,) if allow_credit else ())
    parts = {}
    for item in raw:
        mode = str((item or {}).get("mode") if isinstance(item, dict) else "").strip().lower()
        if mode not in allowed:
            raise PaymentError("A payment can be cash, UPI or card." if not allow_credit
                               else "A payment can be cash, UPI, card or credit.")
        paise = to_paise(item.get("amount"))
        if paise:
            parts[mode] = parts.get(mode, 0) + paise
    if not parts:
        raise PaymentError("Enter how much was paid each way.")
    return parts


def rupees(paise):
    return f"₹{paise // 100:,}" if paise % 100 == 0 else f"₹{paise / 100:,.2f}"


def describe(parts, discount=0):
    """'Cash ₹300 + UPI ₹218' for the edit history."""
    label = " + ".join(f"{LABELS.get(m, m)} {rupees(p)}" for m, p in parts.items()) or "₹0"
    return f"{label}, discount {rupees(discount)}" if discount else label


def fit(parts, due, before_tax=None):
    """Parts that add up to exactly ``due``.

    A screen that shows the price before the cafe's added GST sends parts for that figure;
    they are scaled up to what the customer really pays."""
    total = sum(parts.values())
    if total != due and abs(total - due) > 100:
        if not before_tax or abs(total - before_tax) > 100:
            raise PaymentError(f"The amounts add up to {rupees(total)} but the bill is {rupees(due)}. "
                               "Check the amounts and try again.", 409)
        parts = {m: int((Decimal(p) * due / total).quantize(Decimal(1), rounding=ROUND_HALF_UP)) for m, p in parts.items()}
    # A rounding difference goes on the largest part.
    largest = max(parts, key=parts.get)
    parts = {**parts, largest: parts[largest] + due - sum(parts.values())}
    if min(parts.values()) < 0:
        raise PaymentError("Enter how much was paid each way.")
    return {m: p for m, p in parts.items() if p}


# ------------------------------------------------------------------ rows

def _load(where, **params):
    return [dict(r) for r in db.session.execute(text(f"{SELECT} WHERE {where} ORDER BY id FOR UPDATE"), params).mappings()]


def line_paise(row):
    """What the customer paid for the row, tax included (as every bill screen shows it)."""
    value = float(row["total_with_tax"] or 0)
    return int(round((value if value > 0 else float(row["amount"] or 0)) * 100))


def is_discount(row):
    return str(row["booking_type"] or "").lower() == DISCOUNT_TYPE


def mode_of(row):
    return str(row["mode_of_payment"] or "").strip().lower()


def editable(row):
    """Money this cafe took at its desk. Online, wallet, pass and credit rows are not ours to change."""
    use = str(row["payment_use_case"] or "").strip().lower()
    return (str(row["settlement_status"] or "").lower() in PAID
            and mode_of(row) in DESK_MODES + ("pay_at_cafe",)
            and use in DESK_MODES + ("pay_at_cafe", "")
            and str(row["booking_type"] or "").lower() not in NOT_A_PAYMENT
            and str(row["source_channel"] or "") != "excel_import")


def _use_case(mode, source):
    # Same rule as booking_controller.normalize_payment_use_case.
    return "pay_at_cafe" if mode == "cash" and source == "app" else mode


def _share(row, paise):
    """(money fields for ``paise`` of the row, money fields left)."""
    whole = line_paise(row)
    part = {k: round(float(row[k] or 0) * paise / whole, 2) for k in MONEY}
    if float(row["total_with_tax"] or 0) > 0:
        part["total_with_tax"] = paise / 100
    return part, {k: round(float(row[k] or 0) - part[k], 2) for k in MONEY}


def _update(row, **values):
    sets = ", ".join(f"{k}=:{k}" for k in values)
    db.session.execute(text(f"UPDATE transactions SET {sets}, updated_at=:now WHERE id=:id"),
                       {**values, "id": row["id"], "now": datetime.utcnow()})
    row.update(values)


def _insert(template, **values):
    row = {**{k: template[k] for k in COPIED + MONEY}, **values}
    names = list(row)
    row["id"] = db.session.execute(text(
        f"INSERT INTO transactions({', '.join(names)}, updated_at) VALUES ({', '.join(':' + n for n in names)}, :now) RETURNING id"),
        {**row, "now": datetime.utcnow()}).scalar()
    return row


def _root(row):
    ref = str(row["reference_id"] or "")
    return ref if ref.startswith(SPLIT) else f"{SPLIT}{row['id']}"


def allocate(rows, parts):
    """Record ``rows`` (all being paid together) as paid by ``parts`` ({mode: paise})."""
    charges = [r for r in rows if line_paise(r) > 0]
    discounts = [r for r in rows if line_paise(r) < 0]
    off = -sum(line_paise(r) for r in discounts)
    if sum(line_paise(r) for r in charges) - off != sum(parts.values()):
        raise PaymentError("The amounts do not add up to the bill.", 409)
    if not charges:
        return
    want = dict(parts)
    if discounts:
        # A discount row lowers one part's total, so that part covers more of the charges.
        desk = {m: p for m, p in parts.items() if m != CREDIT} or parts
        holder = max(desk, key=desk.get)
        want[holder] += off
        for row in discounts:
            _update(row, mode_of_payment=holder, payment_use_case=_use_case(holder, row["source_channel"]))
    left = {r["id"]: line_paise(r) for r in charges}
    taken = {r["id"]: {} for r in charges}

    def take(row, mode):
        paise = min(left[row["id"]], want[mode])
        if paise:
            left[row["id"]] -= paise
            want[mode] -= paise
            taken[row["id"]][mode] = taken[row["id"]].get(mode, 0) + paise

    # A row already paid that way keeps it, so its money stays on the shift that took it.
    for row in charges:
        if mode_of(row) in want:
            take(row, mode_of(row))
    for mode in want:
        for row in charges:
            take(row, mode)
    for row in charges:
        chunks = list(taken[row["id"]].items())
        root = _root(row)
        for index, (mode, paise) in enumerate(chunks):
            how = {"mode_of_payment": mode, "payment_use_case": _use_case(mode, row["source_channel"]),
                   "settlement_status": "pending" if mode == CREDIT else "completed"}
            if index == len(chunks) - 1:
                _update(row, **how)
            else:
                part, rest = _share(row, paise)
                _insert(row, **part, **how, reference_id=root)
                _update(row, **rest)


def allocate_ids(ids, parts, before_tax=False):
    """Split rows just written in this request. Returns the parts as recorded."""
    db.session.flush()
    rows = _load("id = ANY(:ids)", ids=[int(i) for i in ids])
    due = sum(line_paise(r) for r in rows)
    parts = fit(parts, due, int(round(sum(float(r["amount"] or 0) for r in rows) * 100)) if before_tax else None)
    allocate(rows, parts)
    db.session.expire_all()  # rows were changed under the ORM
    return parts


def split_rows(rows, tx):
    """``tx`` and the other paid parts of the same payment (ORM rows), for refunds."""
    if not tx:
        return []
    paid = lambda r: str(r.settlement_status or "").lower() in PAID  # noqa: E731
    return [tx] + [r for r in rows if paid(tx) and paid(r) and str(r.reference_id or "") == f"{SPLIT}{tx.id}"
                   and str(r.booking_type or "") != DISCOUNT_TYPE]


def refund_shares(parts, amount):
    """[(row, rupees)] giving ``amount`` back the way it was paid."""
    shares, left = [], round(float(amount), 2)
    for row in parts:
        give = round(min(left, max(float(row.amount or 0), 0.0)), 2)
        if give > 0:
            shares.append((row, give))
            left = round(left - give, 2)
    if left > 0 and parts:  # e.g. a cafe wallet refund that also covers other rows
        shares[:1] = [(parts[0], round((shares[0][1] if shares else 0) + left, 2))]
    return shares


# ------------------------------------------------------------------ correcting a saved payment

def _lock(vendor_id):
    # The same lock refunds and cancellations take for this cafe.
    db.session.execute(text("SELECT pg_advisory_xact_lock(220926, :v)"), {"v": int(vendor_id)})


def _bill(vendor_id, ids):
    """(editable rows, other rows) of everything paid for the same bookings, or the same sale."""
    ids = sorted({int(i) for i in ids})
    chosen = _load("vendor_id=:v AND id = ANY(:ids)", v=int(vendor_id), ids=ids)
    if not chosen or len(chosen) != len(ids):
        raise PaymentError("Payment not found for this cafe. Refresh Transactions.", 404)
    bookings = sorted({r["booking_id"] for r in chosen if r["booking_id"]})
    roots = sorted({_root(r) for r in chosen if not r["booking_id"]})
    rows = _load("""vendor_id=:v AND (booking_id = ANY(:b) OR (booking_id IS NULL AND
                    (id = ANY(:root_ids) OR reference_id = ANY(:roots))))""", v=int(vendor_id), b=bookings, roots=roots,
                 root_ids=[int(r[len(SPLIT):]) for r in roots])
    mine = [r for r in rows if editable(r)]
    if not any(r["id"] in ids for r in mine):
        raise PaymentError("Only money taken at the desk by cash, UPI or card can be changed here.", 409)
    return mine, [r for r in rows if r not in mine]


def _key(rows):
    bookings = sorted({r["booking_id"] for r in rows if r["booking_id"]})
    return f"booking:{bookings[0]}" if bookings else f"sale:{_root(rows[0])[len(SPLIT):]}"


def _parts(rows):
    parts = {}
    for row in rows:
        parts[mode_of(row)] = parts.get(mode_of(row), 0) + line_paise(row)
    return {m: p for m, p in parts.items() if p}


def _discount_locked(mine, others):
    """Why the amount collected cannot change, or None."""
    if any(str(r["booking_type"] or "").lower() in NOT_A_PAYMENT for r in others):
        return "Money was already given back on this bill, so only how it was paid can change."
    if any(str(r["booking_type"] or "").lower() == "monthly_credit_settlement" for r in mine):
        return "This paid off a credit balance, so only how it was paid can change."
    if any(not r["booking_id"] and str(r["booking_type"] or "").lower() == "meals_only" for r in mine):
        # The sale keeps its own total, and a walk-in has no gamer to put a discount row under.
        return "This is a food-only sale, so only how it was paid can change."
    return None


def _table(name):
    return bool(db.session.execute(text("SELECT to_regclass(:t)"), {"t": name}).scalar())


def _shift_closed(vendor_id, rows):
    if not _table("cafe_staff_shifts"):
        return False
    stamps = [r["created_at"] for r in rows if r["created_at"]]
    return bool(stamps and db.session.execute(text("""SELECT 1 FROM cafe_staff_shifts WHERE vendor_id=:v AND closed_at IS NOT NULL
        AND opened_at <= :last AND closed_at > :first LIMIT 1"""), {"v": int(vendor_id), "first": min(stamps), "last": max(stamps)}).scalar())


def _history(vendor_id, key):
    if not _table("cafe_activity_audit"):
        return []
    return [{"by": r["actor_name"], "at": r["created_at"].isoformat() + "Z", **{k: (r["details"] or {}).get(k) for k in ("from", "to", "reason")}}
            for r in db.session.execute(text("""SELECT actor_name, created_at, details FROM cafe_activity_audit
                WHERE vendor_id=:v AND action=:a AND details->>'bill'=:k ORDER BY id DESC LIMIT 20"""),
                {"v": int(vendor_id), "a": AUDIT_ACTION, "k": key}).mappings()]


def _players(vendor_id, rows):
    """(the squad's players, who paid what) of a booking; empty for one player or a sale."""
    from models.booking import Booking
    from services import player_payments
    from services.session_players import session_players
    bookings = [db.session.get(Booking, b) for b in sorted({r["booking_id"] for r in rows if r["booking_id"]})]
    bookings = [b for b in bookings if b]
    if not bookings:
        return [], []
    players = max((session_players(vendor_id, b) for b in bookings), key=len)
    if len(players) < 2:
        return [], []
    paid_by = [p for p in player_payments.view({b.id: b.squad_details for b in bookings}, players) if p["mode"] != CREDIT]
    return [{"position": p["position"], "name": p["name"]} for p in players], paid_by


def _view(vendor_id, mine, others):
    discount = -sum(line_paise(r) for r in mine if line_paise(r) < 0)
    collected = sum(line_paise(r) for r in mine)
    players, paid_by = _players(vendor_id, mine)
    return {
        "players": players, "player_payments": paid_by,
        "transaction_ids": [r["id"] for r in mine],
        "booking_ids": sorted({r["booking_id"] for r in mine if r["booking_id"]}),
        "customer": mine[0]["user_name"],
        "total": (collected + discount) / 100, "discount": discount / 100, "collected": collected / 100,
        "payments": [{"mode": m, "label": LABELS.get(m, m), "amount": p / 100} for m, p in _parts(mine).items()],
        "discount_locked": _discount_locked(mine, others),
        "shift_closed": _shift_closed(vendor_id, mine),
        "history": _history(vendor_id, _key(mine)),
    }


def read(vendor_id, ids):
    return _view(vendor_id, *_bill(vendor_id, ids))


def _merge(rows):
    """Undo earlier splits of the same payment, so repeated edits do not pile up rows."""
    by_id, kept = {r["id"]: r for r in rows}, []
    for row in rows:
        ref = str(row["reference_id"] or "")
        root = by_id.get(int(ref[len(SPLIT):])) if ref.startswith(SPLIT) and not is_discount(row) else None
        if root is None:
            kept.append(row)
            continue
        _update(root, **{k: round(float(root[k] or 0) + float(row[k] or 0), 2) for k in MONEY})
        db.session.execute(text("DELETE FROM transactions WHERE id=:id"), {"id": row["id"]})
    return kept


def _set_discount(rows, paise):
    discounts = [r for r in rows if line_paise(r) < 0]
    rows = [r for r in rows if line_paise(r) >= 0]
    if paise:
        value = paise / 100
        money = {**dict.fromkeys(MONEY, 0.0), "original_amount": value, "discounted_amount": value, "waive_off_amount": value,
                 "amount": -value, "total_with_tax": -value}
        if discounts:
            keep = discounts.pop(0)
            _update(keep, **money)
        else:
            charge = max(rows, key=line_paise)
            keep = _insert(charge, **money, gst_rate=0.0, booking_type=DISCOUNT_TYPE, settlement_status="completed",
                           mode_of_payment=mode_of(charge), payment_use_case=charge["payment_use_case"], reference_id=_root(charge))
        rows.append(keep)
    for row in discounts:
        db.session.execute(text("DELETE FROM transactions WHERE id=:id"), {"id": row["id"]})
    return rows


def edit(vendor_id, ids, parts, discount, expected, actor, reason=None, shares=None):
    """Change how a saved desk payment was collected. ``discount`` in paise, None to keep it.
    ``shares`` names the squad player behind each amount (services.player_payments).

    Dates, shift, items and tax rate stay as they were. Returns the bill as it is now."""
    _lock(vendor_id)
    mine, others = _bill(vendor_id, ids)
    before = _parts(mine)
    collected = sum(before.values())
    if expected is not None and expected != collected:
        raise PaymentError("This payment changed on another screen. Check the new figures and save again.", 409)
    if collected <= 0:
        raise PaymentError("Nothing was collected on this bill, so there is no payment to change.", 409)
    old_discount = -sum(line_paise(r) for r in mine if line_paise(r) < 0)
    new_discount = old_discount if discount is None else discount
    if new_discount != old_discount and (why := _discount_locked(mine, others)):
        raise PaymentError(why, 409)
    due = collected + old_discount - new_discount
    if due <= 0:
        raise PaymentError("The discount must be less than the bill.")
    if sum(parts.values()) != due:
        raise PaymentError(f"The amounts add up to {rupees(sum(parts.values()))} but should be {rupees(due)}.", 409)
    from services import player_payments
    _, paid_by = _players(vendor_id, mine)
    was = sorted((p["player"], p["mode"], int(round(p["amount"] * 100))) for p in paid_by)
    if parts == before and new_discount == old_discount and (
            not shares or was == sorted((s["player"], s["mode"], s["paise"]) for s in shares)):
        return _view(vendor_id, mine, others), False
    rows = _merge(mine)
    if new_discount != old_discount:
        rows = _set_discount(rows, new_discount)
    allocate(rows, parts)
    _sync_sales([r["id"] for r in rows], max(parts, key=parts.get))
    player_payments.spread(_load("id = ANY(:ids) OR (booking_id = ANY(:b) AND reference_id = ANY(:refs))", ids=[r["id"] for r in rows],
                                 b=[r["booking_id"] for r in rows if r["booking_id"]], refs=[_root(r) for r in rows]), shares or [], parts)
    _, now_by = _players(vendor_id, rows)
    if _table("cafe_activity_audit"):
        db.session.execute(text("""INSERT INTO cafe_activity_audit(vendor_id, actor_id, actor_name, action, details, created_at)
            VALUES (:v, :aid, :an, :a, CAST(:d AS json), :now)"""), {
            "v": int(vendor_id), "aid": str(actor.get("staff_id") or "owner")[:80], "an": (actor.get("staff_name") or "Owner")[:120],
            "a": AUDIT_ACTION, "now": datetime.utcnow(), "d": json.dumps({
                "bill": _key(rows), "booking_id": rows[0]["booking_id"], "customer": rows[0]["user_name"],
                "from": player_payments.describe(paid_by, old_discount) if paid_by else describe(before, old_discount),
                "to": player_payments.describe(now_by, new_discount) if now_by else describe(parts, new_discount), "reason": reason})})
    mine, others = _bill(vendor_id, [rows[0]["id"]])
    return _view(vendor_id, mine, others), True


def _sync_sales(ids, mode):
    """Food sales and memberships show their own copy of the method."""
    for table in ("desk_meal_sales", "gamer_memberships"):
        if _table(table):
            db.session.execute(text(f"UPDATE {table} SET mode_of_payment=:m WHERE transaction_id IN :ids")
                               .bindparams(bindparam("ids", expanding=True)), {"m": mode, "ids": ids})
