"""What a cafe knows about a member: Member ID, date of birth, phone and email.

Kept per cafe in ``cafe_member_profiles``. The desk never edits the gamer's own Hash
account; when the cafe has not entered a value, the one on the account is used.
"""
import re
import secrets
from datetime import date, datetime

from sqlalchemy import text

from db.extensions import db
from services.memberships import MembershipError
from services.walkin_contact import public_email, public_phone

CODE_RE = re.compile(r"(?:HM)?-?([0-9A-F]{6})", re.I)


def member_code(value):
    """'hm 3f9a2c', 'HM-3F9A2C' or '3F9A2C' as HM-3F9A2C; None when it isn't a Member ID."""
    raw = re.sub(r"\s", "", str(value or ""))
    match = CODE_RE.fullmatch(raw)
    return f"HM-{match[1].upper()}" if match else None


def clean_details(raw, today):
    """Validated {dob, phone, email}; only the fields that were sent with a value."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise MembershipError("Enter the customer's details.")
    out = {}
    if raw.get("dob"):
        try:
            dob = datetime.strptime(str(raw["dob"]), "%Y-%m-%d").date()
        except ValueError:
            raise MembershipError("Enter the date of birth as YYYY-MM-DD.")
        if not date(today.year - 100, 1, 1) <= dob or dob > today.replace(year=today.year - 3, day=min(today.day, 28)):
            raise MembershipError("Check the date of birth.")
        out["dob"] = dob
    if raw.get("phone"):
        from services.credit_workflow import indian_mobile
        try:
            out["phone"] = indian_mobile(raw["phone"])
        except ValueError as error:
            raise MembershipError(str(error))
    if raw.get("email"):
        email = str(raw["email"]).strip().lower()
        if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}", email):
            raise MembershipError("Enter a valid email address.")
        out["email"] = email
    return out


def profile(vendor_id, user_id):
    """The cafe's values, plus the ones in force after falling back to the Hash account. None if no such user."""
    row = db.session.execute(text("""SELECT u.id, u.name, u.dob AS account_dob, c.phone AS account_phone, c.email AS account_email,
        p.member_code, p.dob, p.phone, p.email FROM users u
        LEFT JOIN LATERAL (SELECT phone, email FROM contact_info WHERE parent_type='user' AND parent_id=u.id ORDER BY id LIMIT 1) c ON true
        LEFT JOIN cafe_member_profiles p ON p.vendor_id=:v AND p.user_id=u.id
        WHERE u.id=:u"""), {"v": int(vendor_id), "u": int(user_id)}).mappings().first()
    if not row:
        return None
    return {
        "id": int(row["id"]), "name": row["name"], "member_code": row["member_code"],
        "cafe": {"dob": row["dob"], "phone": row["phone"], "email": row["email"]},
        "dob": row["dob"] or row["account_dob"],
        "phone": row["phone"] or public_phone(row["account_phone"]),
        "email": row["email"] or public_email(row["account_email"]),
    }


def save_details(vendor_id, user_id, details, issue_code=False):
    """Store the given fields (others stay as they were). issue_code gives a first-time member their ID."""
    if not details and not issue_code:
        return
    db.session.execute(text("""INSERT INTO cafe_member_profiles(vendor_id, user_id, dob, phone, email)
        VALUES (:v, :u, :dob, :phone, :email) ON CONFLICT (vendor_id, user_id) DO UPDATE SET
        dob=COALESCE(excluded.dob, cafe_member_profiles.dob), phone=COALESCE(excluded.phone, cafe_member_profiles.phone),
        email=COALESCE(excluded.email, cafe_member_profiles.email), updated_at=now()"""),
        {"v": int(vendor_id), "u": int(user_id), "dob": details.get("dob"), "phone": details.get("phone"),
         "email": details.get("email")})
    if not issue_code:
        return
    for _ in range(10):
        taken = db.session.execute(text("""UPDATE cafe_member_profiles SET member_code=:c WHERE vendor_id=:v AND user_id=:u
            AND member_code IS NULL AND NOT EXISTS (SELECT 1 FROM cafe_member_profiles WHERE vendor_id=:v AND member_code=:c)
            RETURNING member_code"""), {"v": int(vendor_id), "u": int(user_id), "c": f"HM-{secrets.token_hex(3).upper()}"}).scalar()
        if taken or db.session.execute(text("SELECT member_code FROM cafe_member_profiles WHERE vendor_id=:v AND user_id=:u"),
                                       {"v": int(vendor_id), "u": int(user_id)}).scalar():
            return
    raise MembershipError("Could not create a Member ID. Nothing was charged. Please retry.", 503)


def find_customer(vendor_id, value):
    """User id for a Member ID or a phone number. This cafe's current members win over other accounts with that phone."""
    code = member_code(value)
    if code:
        return db.session.execute(text("SELECT user_id FROM cafe_member_profiles WHERE vendor_id=:v AND member_code=:c"),
                                  {"v": int(vendor_id), "c": code}).scalar()
    digits = re.sub(r"\D", "", str(value or ""))[-10:]
    if len(digits) != 10:
        return None
    return db.session.execute(text("""SELECT f.user_id FROM (
          SELECT user_id FROM cafe_member_profiles WHERE vendor_id=:v AND phone=:d
          UNION SELECT parent_id FROM contact_info
          WHERE parent_type='user' AND right(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'), 10)=:d) f
        LEFT JOIN gamer_memberships m ON m.user_id=f.user_id AND m.vendor_id=:v AND m.status='active'
        GROUP BY f.user_id ORDER BY max(m.ends_on) DESC NULLS LAST, f.user_id LIMIT 1"""),
        {"v": int(vendor_id), "d": digits}).scalar()
