"""Family of the owner or staff, billed to that employee.

The family member is the player on the booking. ``staff_family_bookings`` records whose
family they are, so every charge on that booking (play, food, overtime) can be traced to the
employee. When a charge goes on Gamer credit it goes to the employee's own account
(``credit_user_id``), never to one in the family member's name.
"""
import uuid

from sqlalchemy import text

from db.extensions import db

RELATIONS = ("Spouse", "Son", "Daughter", "Brother", "Sister", "Father", "Mother", "Relative", "Other")
# The cafe's owner login has no vendor_staff row, so it gets an id no employee can have.
OWNER_ID = -1


class StaffFamilyError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def ready():
    """False until sql/20261224_staff_family.sql has been run."""
    return bool(db.session.execute(text("SELECT to_regclass('staff_family_bookings')")).scalar())


def _new_user(name, phone=None, email=None):
    from models.contactInfo import ContactInfo
    from models.user import User
    from services.walkin_contact import storable_contact
    phone, email = storable_contact(phone, email)
    slug = "".join(ch for ch in name.lower() if ch.isalnum())[:16] or "gamer"
    user = User(fid=uuid.uuid4().hex, avatar_path="Not defined", name=name,
                game_username=f"{slug}_{uuid.uuid4().hex[:8]}", parent_type="user", platform="dashboard")
    user.contact_info = ContactInfo(phone=phone, email=email, parent_type="user")
    db.session.add(user)
    db.session.flush()
    return int(user.id)


def _owner(vendor_id):
    """The owner login as a payer, or None when they are also saved as an owner in Team Access."""
    return db.session.execute(text("""SELECT :o AS id, COALESCE(NULLIF(trim(v.owner_name), ''), 'Owner') AS name,
        'owner' AS role FROM vendors v WHERE v.id=:v AND NOT EXISTS (SELECT 1 FROM vendor_staff s WHERE s.vendor_id=v.id
        AND s.role='owner' AND s.is_active IS TRUE AND lower(trim(s.name))=lower(trim(v.owner_name)))"""),
        {"o": OWNER_ID, "v": vendor_id}).mappings().first()


def _staff(vendor_id, staff_id):
    if int(staff_id) == OWNER_ID:
        owner = _owner(vendor_id)
        if not owner:
            raise StaffFamilyError("The owner is now in Team Access. Choose them there and add the family member again.", 404)
        return owner
    row = db.session.execute(text("""SELECT id, name, role, phone, email FROM vendor_staff
        WHERE id=:s AND vendor_id=:v AND is_active IS TRUE"""), {"s": staff_id, "v": vendor_id}).mappings().first()
    if not row:
        raise StaffFamilyError("This team member is no longer active at the cafe.", 404)
    return row


def _credit_user(vendor_id, staff):
    """The gamer whose credit account this employee pays from; matched by their own phone or email."""
    linked = db.session.execute(text("""SELECT a.user_id FROM staff_family_accounts a JOIN users u ON u.id=a.user_id
        WHERE a.vendor_id=:v AND a.staff_id=:s"""), {"v": vendor_id, "s": staff["id"]}).scalar()
    if linked:
        return int(linked)
    if staff["id"] == OWNER_ID:
        # The owner login's phone and email are the cafe's, so the gamer's first name must match too.
        found = db.session.execute(text("""SELECT u.id FROM users u
            JOIN contact_info g ON g.parent_id=u.id AND g.parent_type='user'
            JOIN contact_info c ON c.parent_id=:v AND c.parent_type='vendor'
            WHERE split_part(lower(trim(u.name)), ' ', 1)=split_part(lower(:n), ' ', 1) AND (
                (length(regexp_replace(COALESCE(c.phone,''), '\\D', '', 'g')) >= 10
                 AND right(regexp_replace(COALESCE(g.phone,''), '\\D', '', 'g'), 10)
                   = right(regexp_replace(c.phone, '\\D', '', 'g'), 10))
                OR (c.email <> '' AND lower(g.email)=lower(c.email)))
            ORDER BY u.id LIMIT 1"""), {"v": vendor_id, "n": staff["name"]}).scalar()
        return _link(vendor_id, staff, int(found) if found else _new_user(staff["name"]))
    phone = "".join(ch for ch in str(staff["phone"] or "") if ch.isdigit())[-10:]
    email = str(staff["email"] or "").strip().lower()
    found = None
    if len(phone) == 10:
        found = db.session.execute(text("""SELECT parent_id FROM contact_info WHERE parent_type='user'
            AND right(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'), 10)=:p ORDER BY parent_id LIMIT 1"""),
            {"p": phone}).scalar()
    if not found and email:
        found = db.session.execute(text("""SELECT parent_id FROM contact_info WHERE parent_type='user'
            AND lower(email)=:e ORDER BY parent_id LIMIT 1"""), {"e": email}).scalar()
    return _link(vendor_id, staff, int(found) if found else _new_user(staff["name"], phone or None, email or None))


def _link(vendor_id, staff, user_id):
    db.session.execute(text("""INSERT INTO staff_family_accounts(vendor_id, staff_id, user_id) VALUES (:v, :s, :u)
        ON CONFLICT (vendor_id, staff_id) DO UPDATE SET user_id=excluded.user_id"""),
        {"v": vendor_id, "s": staff["id"], "u": user_id})
    return user_id


def directory(vendor_id):
    """The owner and active team members, with their family. No phone numbers: any cashier can read this."""
    staff = db.session.execute(text("""SELECT s.id, s.name, s.role, a.user_id AS credit_user_id FROM vendor_staff s
        LEFT JOIN staff_family_accounts a ON a.vendor_id=s.vendor_id AND a.staff_id=s.id
        WHERE s.vendor_id=:v AND s.is_active IS TRUE ORDER BY (s.role='owner') DESC, lower(s.name), s.id"""),
        {"v": vendor_id}).mappings().all()
    owner = _owner(vendor_id)
    if owner:
        linked = db.session.execute(text("SELECT user_id FROM staff_family_accounts WHERE vendor_id=:v AND staff_id=:o"),
                                    {"v": vendor_id, "o": OWNER_ID}).scalar()
        staff = [{**owner, "credit_user_id": linked}, *staff]
    family = {}
    for m in db.session.execute(text("""SELECT id, staff_id, name, relation, user_id FROM staff_family_members
            WHERE vendor_id=:v AND is_active ORDER BY lower(name)"""), {"v": vendor_id}).mappings():
        family.setdefault(m["staff_id"], []).append(
            {"id": int(m["id"]), "name": m["name"], "relation": m["relation"], "user_id": int(m["user_id"])})
    return [{**dict(s), "family": family.get(s["id"], [])} for s in staff]


def add_member(vendor_id, staff_id, name, relation, actor):
    from services.credit_workflow import person_name
    try:
        name = person_name(name, "Family member's name")
    except ValueError as error:
        raise StaffFamilyError(str(error))
    relation = str(relation or "").strip().capitalize()
    if relation not in RELATIONS:
        raise StaffFamilyError("Choose how they are related.")
    # One add at a time per cafe, so a double click can't create two people.
    db.session.execute(text("SELECT id FROM vendors WHERE id=:v FOR UPDATE"), {"v": vendor_id})
    staff = _staff(vendor_id, staff_id)
    if db.session.execute(text("""SELECT 1 FROM staff_family_members WHERE vendor_id=:v AND staff_id=:s
            AND lower(name)=lower(:n) AND is_active"""), {"v": vendor_id, "s": staff["id"], "n": name}).scalar():
        raise StaffFamilyError(f"{name} is already saved under {staff['name']}.", 409)
    _credit_user(vendor_id, staff)
    return int(db.session.execute(text("""INSERT INTO staff_family_members(vendor_id, staff_id, name, relation, user_id,
        created_by_staff_id, created_by_staff_name) VALUES (:v, :s, :n, :r, :u, :by, :byname) RETURNING id"""), {
        "v": vendor_id, "s": staff["id"], "n": name, "r": relation, "u": _new_user(name),
        "by": actor.get("id"), "byname": actor.get("name")}).scalar())


def remove_member(vendor_id, member_id):
    """Hides them from the picker. Past bookings keep their record."""
    if not db.session.execute(text("""UPDATE staff_family_members SET is_active=false
            WHERE id=:m AND vendor_id=:v AND is_active RETURNING id"""), {"m": member_id, "v": vendor_id}).scalar():
        raise StaffFamilyError("Family member not found.", 404)


def for_member(vendor_id, member_id):
    """The billing tag for a new booking made for this family member."""
    try:
        member_id = int(member_id)
    except (TypeError, ValueError):
        raise StaffFamilyError("Choose a family member.")
    if not ready():
        raise StaffFamilyError("Staff family sessions need the latest booking database migration (20261224_staff_family.sql).", 503)
    member = db.session.execute(text("""SELECT m.id, m.staff_id, m.name, m.relation, m.user_id FROM staff_family_members m
        JOIN users u ON u.id=m.user_id WHERE m.id=:m AND m.vendor_id=:v AND m.is_active"""),
        {"m": member_id, "v": vendor_id}).mappings().first()
    if not member:
        raise StaffFamilyError("This family member is no longer saved. Add them again.", 404)
    staff = _staff(vendor_id, member["staff_id"])
    return {"staff_id": int(staff["id"]), "staff_name": staff["name"], "staff_role": staff["role"],
            "member_id": int(member["id"]), "member_name": member["name"], "relation": member["relation"],
            "user_id": int(member["user_id"]), "credit_user_id": _credit_user(vendor_id, staff)}


def for_booking(vendor_id, booking_id):
    """The billing tag of an existing booking, or None."""
    if not booking_id or not ready():
        return None
    row = db.session.execute(text("""SELECT f.staff_id, f.staff_name, f.staff_role, f.member_id, f.member_name, f.relation,
        f.credit_user_id, b.user_id FROM staff_family_bookings f JOIN bookings b ON b.id=f.booking_id
        WHERE f.booking_id=:b AND f.vendor_id=:v"""), {"b": int(booking_id), "v": int(vendor_id)}).mappings().first()
    return dict(row) if row else None


def tag_bookings(vendor_id, booking_ids, family):
    db.session.execute(text("""INSERT INTO staff_family_bookings(booking_id, vendor_id, staff_id, staff_name, staff_role,
        member_id, member_name, relation, credit_user_id)
        VALUES (:b, :v, :staff_id, :staff_name, :staff_role, :member_id, :member_name, :relation, :credit_user_id)"""),
        [{**family, "b": int(b), "v": int(vendor_id)} for b in booking_ids])


def set_for_bookings(vendor_id, booking_ids, member_id):
    """Say at settlement whose family played, or clear it (member_id None). The caller commits."""
    if not ready():
        raise StaffFamilyError("Staff family sessions need the latest booking database migration (20261224_staff_family.sql).", 503)
    try:
        ids = sorted({int(b) for b in booking_ids})
    except (TypeError, ValueError):
        ids = []
    if not ids:
        raise StaffFamilyError("Choose the session to settle.")
    params = {"v": int(vendor_id), "ids": ids}
    # Locked, so two desks can't tag the same booking at once.
    found = db.session.execute(text("""SELECT b.id FROM bookings b JOIN available_games g ON g.id=b.game_id
        WHERE b.id=ANY(:ids) AND g.vendor_id=:v ORDER BY b.id FOR UPDATE OF b"""), params).scalars().all()
    if len(found) != len(ids):
        raise StaffFamilyError("Booking not found.", 404)
    family = for_member(vendor_id, member_id) if member_id is not None else None
    # What is already on someone's Gamer credit stays theirs: moving it here would only move the label.
    if db.session.execute(text("""SELECT 1 FROM bookings b LEFT JOIN staff_family_bookings f ON f.booking_id=b.id
            WHERE b.id=ANY(:ids) AND COALESCE(f.credit_user_id, b.user_id) <> COALESCE(CAST(:payer AS integer), b.user_id)
            AND EXISTS (SELECT 1 FROM transactions t WHERE t.booking_id=b.id AND t.payment_use_case='monthly_credit')
            LIMIT 1"""), {**params, "payer": family["credit_user_id"] if family else None}).scalar():
        raise StaffFamilyError("Part of this session is already on Gamer credit, so who pays can't be changed.", 409)
    db.session.execute(text("DELETE FROM staff_family_bookings WHERE vendor_id=:v AND booking_id=ANY(:ids)"), params)
    if family:
        tag_bookings(vendor_id, ids, family)


def credit_note(family):
    """Shown on the employee's credit statement, after what the charge was for."""
    return f" · family: {family['member_name']} ({family['relation']})" if family else ""
