"""Bounded customer lookup across a cafe's complete booking history."""
from sqlalchemy import text

from services.cafe_gamers import saved_gamers_ready
from services.walkin_gamers import one_per_name


def search_booked_customers(session, vendor_id, query, field, limit):
    """Find this cafe's customers: anyone who has booked here or played on a friend's
    booking (only the payer has the transaction), plus anyone the cafe has opened a gamer
    credit account for or saved at the desk (they may not have booked yet).
    """
    limit = max(1, min(int(limit), 25))
    saved = saved_gamers_ready(session)
    columns = {
        "name": ["lower(u.name)"],
        "phone": ["lower(c.phone)"],
        "email": ["lower(c.email)"],
    }
    # Credit accounts keep their own name/phone/email; match those too so the
    # name the cafe typed when opening the account always finds the gamer.
    credit_columns = {
        "name": ["lower(m.customer_name)"],
        "phone": ["lower(m.phone_number)", "lower(m.whatsapp_number)"],
        "email": ["lower(m.email)"],
    }
    keys = [field] if field in columns else list(columns)
    selected = [col for key in keys for col in columns[key]]
    credit_selected = [col for key in keys for col in credit_columns[key]]
    # Treat wildcard characters as customer text rather than SQL patterns.
    prefix = query.strip().lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")

    # A surname finds "Arun Sharma" too, and a number saved as +91... is found without the +91.
    def like_any(cols):
        tests = []
        for column in cols:
            tests.append(f"{column} LIKE :prefix ESCAPE '!'")
            if "name" in column:
                tests.append(f"{column} LIKE :word ESCAPE '!'")
            elif "phone" in column or "whatsapp" in column:
                tests.append(f"{column} LIKE :plus91 ESCAPE '!'")
        return " OR ".join(tests)

    # The phone or email the desk typed can differ from the one on the Hash account.
    saved_selected = [f"lower(p.{key})" for key in keys if key != "name"] if saved else []
    saved_match = f"""OR EXISTS (
                SELECT 1 FROM cafe_member_profiles p
                WHERE p.vendor_id = :vendor_id AND p.user_id = u.id
                AND ({like_any(saved_selected)})
            )""" if saved_selected else ""
    saved_scope = """OR EXISTS (
                SELECT 1 FROM cafe_member_profiles pa
                WHERE pa.vendor_id = :vendor_id AND pa.user_id = u.id
            )""" if saved else ""

    if prefix:
        where_search = f"""AND (
            ({like_any(selected)})
            OR EXISTS (
                SELECT 1 FROM monthly_credit_accounts m
                WHERE m.vendor_id = :vendor_id AND m.user_id = u.id
                AND ({like_any(credit_selected)})
            )
            {saved_match}
        )"""
    else:
        where_search = ""
    rows = session.execute(text(f"""
        SELECT u.id, u.name, c.email, c.phone
        FROM users u
        LEFT JOIN contact_info c ON c.parent_id = u.id AND c.parent_type = 'user'
        WHERE (
            EXISTS (
                SELECT 1 FROM transactions t
                WHERE t.vendor_id = :vendor_id AND t.user_id = u.id
            )
            OR EXISTS (
                SELECT 1 FROM booking_squad_members s
                JOIN transactions st ON st.booking_id = s.booking_id
                WHERE st.vendor_id = :vendor_id AND s.member_user_id = u.id
            )
            OR EXISTS (
                SELECT 1 FROM monthly_credit_accounts ma
                WHERE ma.vendor_id = :vendor_id AND ma.user_id = u.id
            )
            {saved_scope}
        )
        {where_search}
        ORDER BY u.id DESC
        LIMIT :limit
    """), {"vendor_id": int(vendor_id), "prefix": prefix + "%", "word": "% " + prefix + "%",
           "plus91": "+91" + prefix + "%", "limit": limit * 4}).mappings().all()
    # Read a few more than asked: repeats of one walk-in are shown once.
    return one_per_name(session, vendor_id, [dict(row) for row in rows])[:limit]
