"""Whether a cafe charges for play past the booked end (default: yes), and how many
extra minutes staff may round off (not charge) when they end a session (default: none).

hfg-dashboard reads the same ``vendor_extra_time_settings`` table for the time
a PC meters itself (app/services/session_extensions.py extra_time_is_free, round_off_limit).
"""
from sqlalchemy import text


MAX_ROUND_OFF_MINUTES = 10


class ExtraTimeSettingError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def schema_ready(session):
    return bool(session.execute(text("SELECT to_regclass('vendor_extra_time_settings') IS NOT NULL")).scalar())


def charges_extra_time(session, vendor_id):
    if not schema_ready(session):
        return True
    value = session.execute(text("SELECT charge_extra_time FROM vendor_extra_time_settings WHERE vendor_id=:v"),
                            {"v": int(vendor_id)}).scalar()
    return True if value is None else bool(value)


def round_off_ready(session):
    return bool(session.execute(text("""SELECT 1 FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='vendor_extra_time_settings'
          AND column_name='round_off_minutes'""")).scalar())


def round_off_minutes(session, vendor_id):
    """The most extra minutes staff may round off; 0 when the cafe has it switched off."""
    if not round_off_ready(session):
        return 0
    return int(session.execute(text("SELECT round_off_minutes FROM vendor_extra_time_settings WHERE vendor_id=:v"),
                               {"v": int(vendor_id)}).scalar() or 0)


def can_round_off(seconds, limit_minutes):
    """Whole minutes as the End session screen shows them, so 5 min 20 s counts as 5."""
    return limit_minutes > 0 and 0 < seconds and (int(seconds) + 30) // 60 <= limit_minutes


def read(session, vendor_id):
    return {"charge_extra_time": charges_extra_time(session, vendor_id),
            "round_off_minutes": round_off_minutes(session, vendor_id)}


def save(session, vendor_id, payload):
    """Saves the fields that were sent; the others keep their value."""
    payload = payload if isinstance(payload, dict) else {}
    values = {}
    if "round_off_minutes" in payload:
        minutes = payload["round_off_minutes"]
        if type(minutes) is not int or not 0 <= minutes <= MAX_ROUND_OFF_MINUTES:
            raise ExtraTimeSettingError(f"Choose a round off limit from 1 to {MAX_ROUND_OFF_MINUTES} minutes, or switch it off.")
        values["round_off_minutes"] = minutes
    if "charge_extra_time" in payload or not values:
        if not isinstance(payload.get("charge_extra_time"), bool):
            raise ExtraTimeSettingError("Choose Yes or No for charging extra time.")
        values["charge_extra_time"] = payload["charge_extra_time"]
    if not schema_ready(session):
        raise ExtraTimeSettingError("Apply sql/20261228_extra_time_setting.sql before changing this setting.", 503)
    if "round_off_minutes" in values and not round_off_ready(session):
        raise ExtraTimeSettingError("Apply sql/20270101_extra_time_round_off.sql before changing this setting.", 503)
    names = sorted(values)  # only the two column names above
    session.execute(text(f"""INSERT INTO vendor_extra_time_settings(vendor_id,{','.join(names)},updated_at)
        VALUES(:v,{','.join(':' + n for n in names)},now())
        ON CONFLICT(vendor_id) DO UPDATE SET {','.join(f'{n}=excluded.{n}' for n in names)}, updated_at=now()"""),
        {"v": int(vendor_id), **values})
    return read(session, vendor_id)
