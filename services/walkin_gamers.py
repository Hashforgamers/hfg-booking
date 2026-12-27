"""Gamers a cafe knows only by name: no phone, no email.

Nothing but the name tells two of them apart, so one cafe keeps one record per name. Anyone the
cafe can tell apart another way (a credit account, saved details, a membership, a kid account,
money or time in the wallet, staff family) is never matched by name alone.
"""
from sqlalchemy import bindparam, inspect, text
from sqlalchemy.engine import Connection

from services.walkin_contact import is_placeholder_email, is_placeholder_phone

# table -> a row there means this record is more than a name
_OWN_RECORD = {
    "monthly_credit_accounts": "vendor_id = :v",
    "cafe_member_profiles": "vendor_id = :v",
    "staff_family_members": "vendor_id = :v",
    "staff_family_accounts": "vendor_id = :v",
    "gamer_memberships": "vendor_id = :v",
    "cafe_managed_accounts": "vendor_id = :v",
    "cafe_wallets": "vendor_id = :v AND (balance > 0 OR reserved > 0)",
    "time_wallet_accounts": "vendor_id = :v AND (balance_minutes > 0 OR balance_amount > 0)",
}
_known_tables = set()


def _has_table(session, table):
    if table not in _known_tables:
        connection = session if isinstance(session, Connection) else session.connection()
        if not inspect(connection).has_table(table):
            return False
        _known_tables.add(table)
    return True


def _with_own_record(session, vendor_id, user_ids):
    parts = [f"SELECT user_id FROM {table} WHERE {where} AND user_id IN :ids"
             for table, where in _OWN_RECORD.items() if _has_table(session, table)]
    if not parts or not user_ids:
        return set()
    query = text(" UNION ".join(parts)).bindparams(bindparam("ids", expanding=True))
    return {int(row[0]) for row in session.execute(query, {"v": int(vendor_id), "ids": sorted(user_ids)})}


def _key(name):
    return " ".join(str(name or "").lower().split())


def _name_only(row):
    return bool(_key(row["name"])) and is_placeholder_phone(row["phone"]) and is_placeholder_email(row["email"])


def one_per_name(session, vendor_id, rows):
    """Drop repeats of the same name-only gamer from ``rows`` (newest first), keeping the newest."""
    groups = {}
    for row in rows:
        if _name_only(row):
            groups.setdefault(_key(row["name"]), []).append(int(row["id"]))
    repeated = [user_id for ids in groups.values() if len(ids) > 1 for user_id in ids]
    if not repeated:
        return rows
    own = _with_own_record(session, vendor_id, repeated)
    hidden = {user_id for ids in groups.values() for user_id in [i for i in ids if i not in own][1:]}
    return [row for row in rows if int(row["id"]) not in hidden]


def find_walkin(session, vendor_id, name):
    """The id of this cafe's name-only gamer with this name (the one search shows), or None."""
    if not _key(name):
        return None
    rows = session.execute(text("""
        SELECT u.id, u.name, c.phone, c.email
        FROM users u LEFT JOIN contact_info c ON c.parent_id = u.id AND c.parent_type = 'user'
        WHERE lower(u.name) = :name
          AND EXISTS (SELECT 1 FROM transactions t WHERE t.vendor_id = :v AND t.user_id = u.id)
        ORDER BY u.id DESC
    """), {"v": int(vendor_id), "name": str(name).strip().lower()}).mappings().all()
    ids = [int(row["id"]) for row in rows if _name_only(row)]
    own = _with_own_record(session, vendor_id, ids)
    return next((user_id for user_id in ids if user_id not in own), None)
