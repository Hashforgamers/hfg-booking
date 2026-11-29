"""How a cafe charges extra controllers: once per session (default, today's behaviour)
or per hour of the session, billed in 30-minute blocks. Stored additively as
controller_pricing_rules.charge_mode (NULL / missing column = per_session)."""
from decimal import Decimal, ROUND_HALF_UP
from math import ceil

from sqlalchemy import text

PER_SESSION = "per_session"
PER_HOUR = "per_hour"
MODES = (PER_SESSION, PER_HOUR)
BLOCK_MINUTES = 30
_column = {}


def normalize_mode(value):
    value = str(value or "").strip().lower()
    return value if value in MODES else PER_SESSION


def billable_hours(minutes, block=BLOCK_MINUTES):
    """Session length in hours, rounded up to whole blocks (30 min = 0.5 h). At least one block."""
    minutes = max(1, int(minutes or 0))
    return Decimal(ceil(minutes / block) * block) / Decimal(60)


def apply_mode(total, mode, minutes):
    """total = the controllers' price for one charge (tiers already applied)."""
    amount = Decimal(str(total))
    if normalize_mode(mode) == PER_HOUR:
        amount = amount * billable_hours(60 if minutes is None else minutes)
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def charge_mode(session, vendor_id, game_id):
    """The cafe's mode for this console type; per_session until the migration adds the column."""
    if "ok" not in _column:
        _column["ok"] = bool(session.execute(text("""SELECT 1 FROM information_schema.columns
            WHERE table_name='controller_pricing_rules' AND column_name='charge_mode'
              AND table_schema=ANY(current_schemas(false))""")).first())
    if not _column["ok"]:
        return PER_SESSION
    value = session.execute(text("""SELECT charge_mode FROM controller_pricing_rules
        WHERE vendor_id=:v AND available_game_id=:g AND is_active=true LIMIT 1"""), {"v": int(vendor_id), "g": int(game_id)}).scalar()
    return normalize_mode(value)
