"""Exact play window and delay info for the gamer's booking list.

The app reads ``slot.time`` for every booking. When staff push a booking back
(hfg-dashboard delay strikes) or the booking is a flex booking, that slot time
is not the time the gamer actually plays. This module adds the real window and
the delay details next to the existing fields; nothing existing changes.

Every key is always present so the app can branch on ``delayed`` alone:
start_at, end_at (ISO with the IST offset, or null), timing_mode ('flex' or
'slot'), duration_minutes, delayed, delay_minutes, original_start_at,
original_end_at.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from db.extensions import db
from services import flex_timing as ft

_strikes_ready = False


def _strikes_table_ready():
    """cafe_delay_strikes is created by hfg-dashboard's 20261207 migration."""
    global _strikes_ready
    if not _strikes_ready:
        _strikes_ready = bool(db.session.execute(text("SELECT to_regclass('cafe_delay_strikes')")).scalar())
    return _strikes_ready


def _flex_columns_ready():
    from services.flex_booking import schema_ready
    return schema_ready()


def _ist(value):
    """Naive IST datetime from an aware value or a naive UTC value."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ft.IST).replace(tzinfo=None)


def _slot_minutes(start_time, end_time):
    if start_time is None or end_time is None:
        return None
    day = datetime(2000, 1, 1)
    begin, finish = datetime.combine(day, start_time), datetime.combine(day, end_time)
    if finish <= begin:
        finish += timedelta(days=1)
    return int((finish - begin).total_seconds() // 60)


def empty():
    return {"start_at": None, "end_at": None, "timing_mode": "slot", "duration_minutes": None,
            "delayed": False, "delay_minutes": 0, "original_start_at": None, "original_end_at": None}


def merge(window, strikes, slot_start=None, slot_end=None):
    """Combine one booking's stored window with its delay strikes.

    window: {'start_at', 'end_at' (aware or None), 'duration_minutes', 'timing_mode'} or None.
    strikes: rows with minutes, old_start_at, new_start_at (naive UTC), oldest first.
    """
    window = window or {}
    out = empty()
    start, end = _ist(window.get("start_at")), _ist(window.get("end_at"))
    duration = window.get("duration_minutes")
    if not duration and start and end:
        duration = int((end - start).total_seconds() // 60)
    if not duration:
        duration = _slot_minutes(slot_start, slot_end)
    if window.get("timing_mode") == "flex" and start:
        out["timing_mode"] = "flex"
    if strikes:
        total = sum(int(s["minutes"] or 0) for s in strikes)
        first, last = strikes[0], strikes[-1]
        latest = _ist(last["new_start_at"])
        original = _ist(first["old_start_at"])
        if original is None and latest is not None:
            original = latest - timedelta(minutes=total)
        if start is None and latest is not None:
            # Flex columns missing: the strike still knows the new start.
            start = latest
            end = latest + timedelta(minutes=duration) if duration else None
        out.update(delayed=True, delay_minutes=total, original_start_at=ft.iso(original),
                   original_end_at=ft.iso(original + timedelta(minutes=duration)) if original and duration else None)
    if start is not None:
        out["start_at"], out["end_at"] = ft.iso(start), ft.iso(end)
    out["duration_minutes"] = int(duration) if duration else None
    return out


def load(rows):
    """{booking_id: fields} for the compact rows (each needs booking_id, start_time, end_time)."""
    ids = sorted({int(r["booking_id"]) for r in rows})
    if not ids:
        return {}
    windows, strikes = {}, {}
    if _flex_columns_ready():
        for r in db.session.execute(text("""SELECT id,start_at,end_at,duration_minutes,timing_mode FROM bookings
                WHERE id=ANY(:ids) AND start_at IS NOT NULL"""), {"ids": ids}).mappings():
            windows[int(r["id"])] = dict(r)
    if _strikes_table_ready():
        for r in db.session.execute(text("""SELECT delayed_booking_id,minutes,old_start_at,new_start_at
                FROM cafe_delay_strikes WHERE delayed_booking_id=ANY(:ids)
                ORDER BY created_at, id"""), {"ids": ids}).mappings():
            strikes.setdefault(int(r["delayed_booking_id"]), []).append(r)
    return {int(r["booking_id"]): merge(windows.get(int(r["booking_id"])), strikes.get(int(r["booking_id"])),
                                        r.get("start_time"), r.get("end_time"))
            for r in rows}
