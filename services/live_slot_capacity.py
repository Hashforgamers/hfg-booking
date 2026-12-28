"""Cap scheduled capacity by physical consoles still held by live bookings."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import text
from db.extensions import db


def out_of_service_sql():
    """SQL condition: station `c` was taken out of service in the dashboard."""
    if db.session.execute(text("SELECT to_regclass('maintenance_status')")).scalar() is None:
        return "false"
    return """EXISTS (SELECT 1 FROM maintenance_status m WHERE m.console_id=c.id
        AND lower(COALESCE(m.available_status, '')) LIKE '%maintenance%')"""


def load_console_holds(vendor_id, game_ids):
    # Include overdue current rows so the near-term overtime hold survives midnight.
    # Include squad assignments and deduplicate physical consoles, not booking rows.
    rows = db.session.execute(text(f"""
        SELECT DISTINCT a.available_game_id, c.id AS console_id,
            d.book_status, d.date, d.start_time, d.end_time, {out_of_service_sql()} AS out_of_service
        FROM consoles c
        JOIN available_game_console a ON a.console_id=c.id
        LEFT JOIN (vendor_{int(vendor_id)}_dashboard d
            LEFT JOIN bookings b ON b.id=d.book_id)
          ON d.book_status IN ('current','upcoming') AND
            (d.console_id=c.id OR
             COALESCE(b.squad_details::jsonb->'assigned_console_ids','[]'::jsonb)
                 @> to_jsonb(c.id))
        WHERE c.vendor_id=:vendor AND a.available_game_id=ANY(:games)
    """), {"vendor": vendor_id, "games": list(game_ids)}).mappings()
    result = {}
    for row in rows:
        result.setdefault(row['available_game_id'], {}).setdefault(row['console_id'], []).append(dict(row))
    return result


def out_of_service_units(holds, game_id, day, start_time, end_time):
    """Stations out of service that no booking holds in this slot.

    The dated slot rows still count them as sellable. One that a booking holds
    has already been taken off those rows.
    """
    broken = {console: rows for console, rows in holds.get(game_id, {}).items() if rows[0].get('out_of_service')}
    return free_console_capacity({game_id: broken}, game_id, day, start_time, end_time, count_out_of_service=True) if broken else 0


def free_console_capacity(holds, game_id, day, start_time, end_time, now=None, count_out_of_service=False):
    """Reserve scheduled intervals plus the current/next half-hour for live play.

    A forgotten checkout must not remove availability for the rest of the day
    or future dates. Physical check-in still requires a released console.
    A station out of service is never free.
    """
    now = now or datetime.now(ZoneInfo("Asia/Kolkata"))
    if now.tzinfo is not None:
        now = now.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    overtime_end = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0) + timedelta(hours=1)
    if isinstance(day, str):
        day = datetime.strptime(day, '%Y-%m-%d').date()
    start = datetime.combine(day, start_time)
    end = datetime.combine(day, end_time)
    if end <= start:
        end += timedelta(days=1)
    free = 0
    for bookings in holds.get(game_id, {}).values():
        occupied = not count_out_of_service and any(b.get('out_of_service') for b in bookings)
        for booking in bookings:
            if booking['book_status'] not in ('current', 'upcoming'):
                continue
            reserved_start = datetime.combine(booking['date'], booking['start_time'])
            reserved_end = datetime.combine(booking['date'], booking['end_time'])
            if reserved_end <= reserved_start:
                reserved_end += timedelta(days=1)
            if booking['book_status'] == 'current':
                reserved_end = max(reserved_end, overtime_end)
            if start < reserved_end and reserved_start < end:
                occupied = True
                break
        if not occupied:
            free += 1
    return free
