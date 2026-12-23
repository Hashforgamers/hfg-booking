"""Cafe memberships: plans, who is a member, and what a member saves on a bill.

A plan gives % off PC time, % off console/room time, % off food, and a monthly
allowance of free off-peak PC minutes. Every amount is whole rupees, rounded half up.
Free minutes come off first; the gaming % then applies to what is left. In the member's
birthday month the plan's birthday % replaces the gaming % when it is higher.
"""
import re
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import text

from db.extensions import db

DEFAULT_SETTINGS = {"offpeak_start": "10:00", "offpeak_end": "16:00", "offpeak_weekdays_only": False}
PERCENT_FIELDS = ("pc_discount_percent", "console_discount_percent", "food_discount_percent", "birthday_discount_percent")
MAX_PERKS = 10


class MembershipError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def rupees(value):
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _whole(value, low, high, label):
    if isinstance(value, bool):
        raise MembershipError(f"{label} must be a whole number.")
    try:
        number = Decimal(str(value))
    except Exception:
        raise MembershipError(f"{label} must be a whole number.")
    if not number.is_finite() or number != number.to_integral_value() or not low <= number <= high:
        raise MembershipError(f"{label} must be a whole number from {low} to {high}.")
    return int(number)


def validate_plan(raw):
    if not isinstance(raw, dict):
        raise MembershipError("Enter the plan details.")
    name = re.sub(r"\s+", " ", str(raw.get("name") or "")).strip()
    if not 1 <= len(name) <= 60:
        raise MembershipError("Enter a plan name of up to 60 characters.")
    plan = {
        "name": name,
        "price": _whole(raw.get("price"), 1, 1000000, "Price"),
        "duration_days": _whole(raw.get("duration_days", 30), 1, 366, "Days valid"),
        "free_offpeak_minutes": _whole(raw.get("free_offpeak_minutes", 0), 0, 10080, "Free off-peak minutes"),
    }
    for field in PERCENT_FIELDS:
        plan[field] = _whole(raw.get(field, 0), 0, 100, field.replace("_", " ").replace(" percent", " %").capitalize())
    perks = raw.get("perks", [])
    if not isinstance(perks, list) or len(perks) > MAX_PERKS:
        raise MembershipError(f"Add up to {MAX_PERKS} perks.")
    clean = []
    for perk in perks:
        perk = re.sub(r"\s+", " ", str(perk or "")).strip()
        if len(perk) > 80:
            raise MembershipError("Keep each perk under 80 characters.")
        if perk:
            clean.append(perk)
    plan["perks"] = clean
    plan["is_featured"] = raw.get("is_featured") is True
    return plan


def _clock(value, label):
    if isinstance(value, time):
        return value
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", str(value or "").strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise MembershipError(f"Enter {label} as HH:MM.")
    return time(int(match[1]), int(match[2]))


def validate_settings(raw):
    if not isinstance(raw, dict):
        raise MembershipError("Enter the off-peak hours.")
    start = _clock(raw.get("offpeak_start"), "the off-peak start")
    end = _clock(raw.get("offpeak_end"), "the off-peak end")
    if start == end:
        raise MembershipError("Off-peak start and end can't be the same time.")
    weekdays = raw.get("offpeak_weekdays_only", False)
    if not isinstance(weekdays, bool):
        raise MembershipError("Choose whether off-peak is weekdays only.")
    return {"offpeak_start": start.strftime("%H:%M"), "offpeak_end": end.strftime("%H:%M"),
            "offpeak_weekdays_only": weekdays}


def get_settings(vendor_id):
    row = db.session.execute(text("""SELECT offpeak_start, offpeak_end, offpeak_weekdays_only
        FROM membership_settings WHERE vendor_id=:v"""), {"v": vendor_id}).mappings().first()
    if not row:
        return dict(DEFAULT_SETTINGS)
    return {"offpeak_start": row["offpeak_start"].strftime("%H:%M"), "offpeak_end": row["offpeak_end"].strftime("%H:%M"),
            "offpeak_weekdays_only": bool(row["offpeak_weekdays_only"])}


def offpeak_minutes(spans, settings):
    """Minutes of the [start, end) datetime spans that fall inside the cafe's off-peak window."""
    start = _clock(settings["offpeak_start"], "off-peak start")
    end = _clock(settings["offpeak_end"], "off-peak end")
    total = 0
    for span_start, span_end in spans:
        day = span_start.date() - timedelta(days=1)
        while day <= span_end.date():
            if not settings.get("offpeak_weekdays_only") or day.weekday() < 5:
                window_start = datetime.combine(day, start)
                window_end = datetime.combine(day + timedelta(days=1) if end <= start else day, end)
                overlap = (min(span_end, window_end) - max(span_start, window_start)).total_seconds()
                if overlap > 0:
                    total += overlap
            day += timedelta(days=1)
    return int(total // 60)


def active_membership(vendor_id, user_id, on_day=None, lock=False):
    """The member's plan on that day (the one ending soonest if renewals overlap), or None."""
    if not user_id:
        return None
    on_day = on_day or date.today()
    row = db.session.execute(text("""SELECT id, user_id, plan_id, plan, starts_on, ends_on, price
        FROM gamer_memberships WHERE vendor_id=:v AND user_id=:u AND status='active'
        AND starts_on <= :d AND ends_on >= :d ORDER BY ends_on, id LIMIT 1""" + (" FOR UPDATE" if lock else "")),
        {"v": vendor_id, "u": int(user_id), "d": on_day}).mappings().first()
    if not row:
        return None
    used = db.session.execute(text("""SELECT COALESCE(SUM(f.minutes), 0) FROM membership_free_minutes f
        LEFT JOIN bookings b ON b.id = f.booking_id
        WHERE f.membership_id=:m AND COALESCE(lower(b.status), '') NOT IN ('cancelled', 'canceled', 'rejected')"""),
        {"m": row["id"]}).scalar() or 0
    plan = dict(row["plan"])
    if "birthday_discount_percent" not in plan:
        # Sold before birthday offers existed: give the member the plan's current one.
        plan["birthday_discount_percent"] = int(db.session.execute(text(
            "SELECT birthday_discount_percent FROM membership_plans WHERE id=:p"), {"p": row["plan_id"]}).scalar() or 0)
    who = db.session.execute(text("""SELECT p.member_code, COALESCE(p.dob, u.dob) AS dob FROM users u
        LEFT JOIN cafe_member_profiles p ON p.user_id=u.id AND p.vendor_id=:v WHERE u.id=:u"""),
        {"v": vendor_id, "u": int(user_id)}).mappings().first() or {}
    dob = who.get("dob")
    allowance = int(plan.get("free_offpeak_minutes") or 0)
    return {
        "id": int(row["id"]), "user_id": int(row["user_id"]), "plan_id": row["plan_id"], "plan": plan,
        "starts_on": row["starts_on"].isoformat(), "ends_on": row["ends_on"].isoformat(), "price": int(row["price"]),
        "free_minutes_used": int(used), "free_minutes_left": max(0, allowance - int(used)),
        "member_code": who.get("member_code"), "dob_missing": dob is None,
        "birthday_month": bool(dob and dob.month == on_day.month),
    }


def member_discount(membership, console_group, gaming_net, meals_total, total_minutes, offpeak):
    """What the member saves. console_group 'pc' uses the PC % and free minutes; any other uses the console %."""
    zero = {"free_minutes": 0, "free_minutes_value": 0, "gaming_discount": 0, "food_discount": 0, "total": 0,
            "gaming_percent": 0, "food_percent": 0, "birthday": False}
    if not membership:
        return zero
    plan = membership["plan"]
    gaming_net = max(Decimal(str(gaming_net or 0)), Decimal(0))
    meals_total = max(Decimal(str(meals_total or 0)), Decimal(0))
    is_pc = str(console_group or "").lower() == "pc"
    free = min(int(membership.get("free_minutes_left") or 0), int(offpeak or 0), int(total_minutes or 0)) if is_pc else 0
    free_value = rupees(gaming_net * free / Decimal(total_minutes)) if free and total_minutes else 0
    free_value = min(free_value, rupees(gaming_net))
    gaming_percent = int(plan.get("pc_discount_percent" if is_pc else "console_discount_percent") or 0)
    birthday_percent = int(plan.get("birthday_discount_percent") or 0) if membership.get("birthday_month") else 0
    birthday = birthday_percent > gaming_percent
    gaming_percent = max(gaming_percent, birthday_percent)
    gaming = rupees(max(gaming_net - free_value, Decimal(0)) * gaming_percent / 100)
    food_percent = int(plan.get("food_discount_percent") or 0)
    food = rupees(meals_total * food_percent / 100)
    return {"free_minutes": free, "free_minutes_value": free_value,
            "gaming_discount": gaming, "food_discount": food, "total": free_value + gaming + food,
            "gaming_percent": gaming_percent, "food_percent": food_percent, "birthday": birthday and gaming > 0}


def record_free_minutes(membership, booking_id, minutes, amount):
    if membership and minutes > 0:
        db.session.execute(text("""INSERT INTO membership_free_minutes(membership_id, booking_id, minutes, amount)
            VALUES (:m, :b, :n, :a) ON CONFLICT (membership_id, booking_id) DO NOTHING"""),
            {"m": membership["id"], "b": int(booking_id), "n": int(minutes), "a": int(amount)})


def public_plan(row):
    return {
        "id": int(row["id"]), "name": row["name"], "price": int(row["price"]), "duration_days": int(row["duration_days"]),
        "pc_discount_percent": int(row["pc_discount_percent"]), "console_discount_percent": int(row["console_discount_percent"]),
        "food_discount_percent": int(row["food_discount_percent"]),
        "birthday_discount_percent": int(row["birthday_discount_percent"]), "free_offpeak_minutes": int(row["free_offpeak_minutes"]),
        "perks": list(row["perks"] or []), "is_featured": bool(row["is_featured"]), "is_active": bool(row["is_active"]),
        "archived": bool(row["archived"]), "sort_order": int(row["sort_order"]), "revision": int(row["revision"]),
    }


def plan_snapshot(plan):
    keys = ("name", "price", "duration_days", "free_offpeak_minutes", "perks", *PERCENT_FIELDS)
    return {key: plan[key] for key in keys}


def upgrade_terms(current, plan, today):
    """What moving a member to a bigger plan today costs, or None when it isn't an upgrade.

    The unused days of the current plan (today included) are taken off the new plan's price,
    and the new plan then runs its full length from today."""
    old = current["plan"]
    ends = date.fromisoformat(current["ends_on"])
    length = (ends - date.fromisoformat(current["starts_on"])).days + 1
    left = min((ends - today).days + 1, length)
    if plan["id"] == current["plan_id"] or plan["price"] <= int(old["price"]) or left < 1:
        return None
    credit = rupees(Decimal(int(old["price"])) * left / Decimal(length))
    if credit >= plan["price"]:
        return None
    return {"membership_id": current["id"], "from_plan": old["name"], "days_left": left,
            "credit": credit, "price": plan["price"] - credit}
