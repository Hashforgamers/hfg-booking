"""The name gamers and owners see: the cafe's display name, or its registered name when none is set."""
from sqlalchemy import text
from db.extensions import db

# For queries that already read vendors as v.
CAFE_NAME = "COALESCE(NULLIF(trim(v.display_name),''),trim(v.cafe_name))"


def cafe_name(vendor_id):
    return db.session.execute(text(f'SELECT {CAFE_NAME} FROM vendors v WHERE v.id=:v'), {'v': vendor_id}).scalar()
