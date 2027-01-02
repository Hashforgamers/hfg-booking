"""Gamers a cafe has saved before they play there: a name and a phone, no booking.

The link is the cafe's own row in ``cafe_member_profiles`` (sql/20261223_membership_customers.sql),
the same place the desk keeps a member's details. It has no Member ID until a membership is sold.
"""
import random

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

_ready = False


def saved_gamers_ready(session):
    """False until the table exists, so customer search keeps working before the SQL is run."""
    global _ready
    if not _ready:
        connection = session if isinstance(session, Connection) else session.connection()
        _ready = inspect(connection).has_table("cafe_member_profiles")
    return _ready


def find_account(phone, email):
    """The Hash account already using this phone (saved with or without +91) or, failing that, this email."""
    from models.contactInfo import ContactInfo
    from models.user import User
    for column, values in ((ContactInfo.phone, [phone, f"+91{phone}", f"91{phone}"] if phone else []),
                           (ContactInfo.email, [email] if email else [])):
        if not values:
            continue
        user = (User.query.join(ContactInfo, (ContactInfo.parent_id == User.id) & (ContactInfo.parent_type == "user"))
                .filter(column.in_(values)).order_by(User.id).first())
        if user:
            return user
    return None


def create_account(name, phone, email):
    """A new Hash account made at the desk. Flushed, not committed."""
    from db.extensions import db
    from models.contactInfo import ContactInfo
    from models.user import User
    from services.walkin_contact import storable_contact
    from utils.common import generate_fid
    slug = "".join(ch for ch in name.lower() if ch.isalnum() or ch == " ").strip().replace(" ", "_") or "gamer"
    username = f"{slug}{random.randint(1000, 9999)}"
    while User.query.filter_by(game_username=username).first():
        username = f"{slug}{random.randint(1000, 9999)}"
    phone, email = storable_contact(phone, email)
    user = User(fid=generate_fid(), avatar_path="Not defined", name=name, game_username=username,
                parent_type="user", platform="dashboard")
    db.session.add(user)
    db.session.flush()
    user.contact_info = ContactInfo(email=email, phone=phone, parent_id=user.id, parent_type="user")
    db.session.flush()
    return user


def is_cafe_gamer(session, vendor_id, user_id):
    """Booked here, played on a friend's booking here, has a credit account here, or was saved at the desk."""
    saved = ("OR EXISTS (SELECT 1 FROM cafe_member_profiles WHERE vendor_id=:v AND user_id=:u)"
             if saved_gamers_ready(session) else "")
    return bool(session.execute(text(f"""SELECT 1 WHERE
        EXISTS (SELECT 1 FROM transactions WHERE vendor_id=:v AND user_id=:u)
        OR EXISTS (SELECT 1 FROM booking_squad_members m JOIN transactions t ON t.booking_id=m.booking_id
            WHERE t.vendor_id=:v AND m.member_user_id=:u)
        OR EXISTS (SELECT 1 FROM monthly_credit_accounts WHERE vendor_id=:v AND user_id=:u)
        {saved}"""),
        {"v": int(vendor_id), "u": int(user_id)}).first())
