"""Whether a cafe charges for play past the booked end (default: yes).

hfg-dashboard reads the same ``vendor_extra_time_settings`` table for the time
a PC meters itself (app/services/session_extensions.py extra_time_is_free).
"""
from sqlalchemy import text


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


def save(session, vendor_id, payload):
    value = payload.get("charge_extra_time") if isinstance(payload, dict) else None
    if not isinstance(value, bool):
        raise ExtraTimeSettingError("Choose Yes or No for charging extra time.")
    if not schema_ready(session):
        raise ExtraTimeSettingError("Apply sql/20261228_extra_time_setting.sql before changing this setting.", 503)
    session.execute(text("""INSERT INTO vendor_extra_time_settings(vendor_id,charge_extra_time,updated_at)
        VALUES(:v,:charge,now())
        ON CONFLICT(vendor_id) DO UPDATE SET charge_extra_time=excluded.charge_extra_time, updated_at=now()"""),
        {"v": int(vendor_id), "charge": value})
    return value
