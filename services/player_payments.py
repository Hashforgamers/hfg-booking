"""Who in a squad paid what, and how.

Each entry lives in ``squad_details["player_payments"]`` of the booking it was paid for:
{booking_id, player, name, mode, amount}. ``player`` is the position on the session's
player list (1 is the main person) and ``amount`` is rupees. The ``transactions`` rows
stay the only record of the money itself; this only names the payer.

Nothing here commits. Amounts are handled in paise.
"""
from datetime import datetime

from db.extensions import db
from services.player_joins import details_of

KEY = "player_payments"
MAX_PLAYERS = 100


def parse(raw):
    """[{mode, amount, player, name}] -> shares, or [] when the payment was not split by player.

    Call after desk_payments.parse_parts, which checks the modes and amounts."""
    from services.desk_payments import PaymentError, to_paise
    items = [i for i in raw or [] if isinstance(i, dict) and to_paise(i.get("amount"))]
    if not any(i.get("player") is not None for i in items):
        return []
    shares = []
    for item in items:
        player = item.get("player")
        if isinstance(player, bool) or not isinstance(player, int) or not 1 <= player <= MAX_PLAYERS:
            raise PaymentError("Choose which player paid each amount.")
        shares.append({"player": player, "name": " ".join(str(item.get("name") or "").split())[:120] or None,
                       "mode": str(item["mode"]).strip().lower(), "paise": to_paise(item["amount"])})
    return shares


def fit(shares, parts):
    """Shares that add up to what was really recorded each way (tax added, rounding)."""
    out = []
    for mode, due in parts.items():
        mine = [s for s in shares if s["mode"] == mode]
        total = sum(s["paise"] for s in mine)
        if not total:
            continue
        scaled = [dict(s, paise=s["paise"] * due // total) for s in mine]
        scaled[0]["paise"] += due - sum(s["paise"] for s in scaled)
        out += scaled
    return sorted((s for s in out if s["paise"] > 0), key=lambda s: s["player"])


def entries(booking_id, details):
    """The booking's own entries; a copied booking does not inherit the original's payers."""
    found = details_of(details).get(KEY)
    return [e for e in found if isinstance(e, dict) and e.get("booking_id") == booking_id] if isinstance(found, list) else []


def _save(booking_id, shares, keep):
    from services.session_players import _write_details

    def change(row_id, details):
        kept = [e for e in entries(row_id, details) if keep(e)]
        added = [{"booking_id": row_id, "player": s["player"], "name": s["name"], "mode": s["mode"], "amount": s["paise"] / 100,
                  "at": datetime.utcnow().isoformat() + "Z"} for s in shares]
        if kept or added:
            details[KEY] = kept + added
        else:
            details.pop(KEY, None)
    _write_details([booking_id], change)
    db.session.expire_all()


def add(booking_id, shares, parts):
    """These players just paid ``parts`` on one booking."""
    if shares:
        _save(int(booking_id), fit(shares, parts), lambda e: True)


def spread(rows, shares, parts):
    """Name the payers of ``rows``, the whole payment of one or more bookings, replacing what was
    saved for it. No shares: nobody knows any more who paid, so the old names go."""
    from services.desk_payments import CREDIT, line_paise, mode_of
    bookings = sorted({r["booking_id"] for r in rows if r["booking_id"]})
    left = fit(shares, parts) if shares else []
    for booking_id in bookings:
        room = {}
        for row in rows:
            if row["booking_id"] == booking_id:
                room[mode_of(row)] = room.get(mode_of(row), 0) + line_paise(row)
        mine = []
        for share in left:
            use = share["paise"] if booking_id == bookings[-1] else min(share["paise"], max(room.get(share["mode"], 0), 0))
            if use:
                mine.append(dict(share, paise=use))
                share["paise"] -= use
                room[share["mode"]] = room.get(share["mode"], 0) - use
        # Money on credit is not part of a desk payment edit.
        _save(booking_id, mine, lambda e: e.get("mode") == CREDIT)


def view(details_by_booking, players):
    """[{player, name, mode, label, amount}] over the given bookings, one line per player and mode."""
    from services.desk_payments import LABELS
    names = {p["position"]: p["name"] for p in players or [] if p.get("name")}
    sums = {}
    for booking_id, details in details_by_booking.items():
        for e in entries(booking_id, details):
            line = sums.setdefault((e["player"], e["mode"]), {"player": e["player"], "mode": e["mode"], "amount": 0,
                                   "label": LABELS.get(e["mode"], e["mode"]), "name": names.get(e["player"]) or e.get("name") or f"Player {e['player']}"})
            line["amount"] = round(line["amount"] + float(e.get("amount") or 0), 2)
    return [sums[k] for k in sorted(sums)]


def describe(lines, discount=0):
    """'Asha Cash ₹300 + Dev UPI ₹218' for the edit history. ``lines`` as in view()."""
    from services.desk_payments import rupees
    label = " + ".join(f"{l['name']} {l['label']} {rupees(int(round(l['amount'] * 100)))}" for l in lines)
    return f"{label}, discount {rupees(discount)}" if discount else label
