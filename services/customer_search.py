"""Bounded customer lookup across a cafe's complete booking history."""
from sqlalchemy import text


def search_booked_customers(session, vendor_id, query, field, limit):
    """Find this cafe's customers: anyone who has booked here, plus anyone
    the cafe has opened a gamer credit account for (they may not have booked yet).
    """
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

    def like_any(cols):
        return " OR ".join(f"{column} LIKE :prefix ESCAPE '!'" for column in cols)

    if prefix:
        where_search = f"""AND (
            ({like_any(selected)})
            OR EXISTS (
                SELECT 1 FROM monthly_credit_accounts m
                WHERE m.vendor_id = :vendor_id AND m.user_id = u.id
                AND ({like_any(credit_selected)})
            )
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
                SELECT 1 FROM monthly_credit_accounts ma
                WHERE ma.vendor_id = :vendor_id AND ma.user_id = u.id
            )
        )
        {where_search}
        ORDER BY u.id DESC
        LIMIT :limit
    """), {"vendor_id": int(vendor_id), "prefix": prefix + "%", "limit": max(1, min(int(limit), 25))}).mappings().all()
    return [dict(row) for row in rows]
