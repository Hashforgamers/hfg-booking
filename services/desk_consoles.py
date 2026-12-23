"""Physical console compatibility and full-window reservation for desk rates."""
from datetime import datetime, timedelta
from sqlalchemy import text
from db.extensions import db


def consoles(vendor, game):
    return [dict(row) for row in db.session.execute(text('''SELECT c.id,c.model_number AS name,
        max(h.screen_size_inches) AS screen_size_inches FROM consoles c
        JOIN available_game_console a ON a.console_id=c.id
        LEFT JOIN hardware_specifications h ON h.console_id=c.id
        WHERE c.vendor_id=:v AND a.available_game_id=:g GROUP BY c.id,c.model_number ORDER BY c.id'''),dict(v=vendor,g=game)).mappings()]


def validate_mapping(vendor, game, definition):
    ids=definition.get('console_ids',[])
    allowed={row['id']:row for row in consoles(vendor,game)}
    for cid in ids:
        if cid not in allowed:
            raise ValueError('Choose consoles belonging to this cafe and device type.')
        if definition.get('screen_size_inches') and allowed[cid]['screen_size_inches'] != definition['screen_size_inches']:
            raise ValueError('Linked consoles must match the rate card TV size. Update Console Management first.')


def windows(day, slots):
    result=[]
    for slot in slots:
        start=datetime.combine(day,slot.start_time);end=datetime.combine(day,slot.end_time)
        if end<=start:end+=timedelta(days=1)
        result.append((start,end))
    if not result:raise ValueError('Choose session times.')
    return result


def chain_ids(vendor, booking_id):
    """The booking being extended plus the rest of its live chain (same player, same console,
    still current/upcoming). None of these is a conflict for its own extension."""
    row=db.session.execute(text(f'''SELECT book_id,user_id,console_id FROM VENDOR_{int(vendor)}_DASHBOARD WHERE book_id=:b'''),dict(b=int(booking_id))).mappings().first()
    if not row:return [int(booking_id)]
    rest=db.session.execute(text(f'''SELECT book_id FROM VENDOR_{int(vendor)}_DASHBOARD
        WHERE user_id=:u AND console_id=:c AND book_status IN ('current','upcoming')'''),dict(u=row['user_id'],c=row['console_id'])).scalars().all()
    return sorted({int(booking_id),*[int(b) for b in rest]})


def available(vendor, game, definition, spans, lock=False, exclude_booking_ids=()):
    """Linked consoles free for every span. exclude_booking_ids are an extension's own
    bookings: they (and a QR/kiosk claim made for them) are not a conflict."""
    skip=[int(b) for b in exclude_booking_ids]
    claim_has_bookings=bool(skip) and bool(db.session.execute(text('''SELECT 1 FROM information_schema.columns
        WHERE table_name='cafe_play_sessions' AND column_name='booking_ids' AND table_schema=ANY(current_schemas(false))''')).first())
    validate_mapping(vendor,game,definition)
    mapped=set(definition.get('console_ids',[]))
    if not mapped:raise ValueError('Link physical consoles to this rate card in Console Pricing before booking.')
    if lock:
        # Serialize assignments in a consistent order through the existing console guards.
        db.session.execute(text('SELECT id FROM consoles WHERE vendor_id=:v AND id=ANY(:ids) ORDER BY id FOR UPDATE'),dict(v=vendor,ids=sorted(mapped))).all()
    result=[]
    for row in consoles(vendor,game):
        cid=row['id']
        if cid not in mapped:continue
        if db.session.execute(text("SELECT 1 FROM maintenance_status WHERE console_id=:c AND lower(available_status) LIKE '%maintenance%'"),dict(c=cid)).first():continue
        conflict=False
        for start,end in spans:
            conflict=db.session.execute(text(f'''SELECT 1 FROM VENDOR_{int(vendor)}_DASHBOARD d
                LEFT JOIN bookings b ON b.id=d.book_id
                WHERE d.book_status IN ('current','upcoming')
                  AND NOT (d.book_id = ANY(CAST(:skip AS integer[])))
                  AND (d.console_id=:c OR COALESCE(b.squad_details::jsonb->'assigned_console_ids','[]'::jsonb) @> to_jsonb(CAST(:c AS integer)))
                  AND (d.book_status='current' OR (d.date+d.start_time<:end AND :start<d.date+d.end_time+
                    CASE WHEN d.end_time<=d.start_time THEN interval '1 day' ELSE interval '0 day' END)) LIMIT 1'''),dict(c=cid,start=start,end=end,skip=skip)).first()
            if conflict:break
            # QR/kiosk claims share the same physical devices.
            own_claim='''AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(booking_ids::jsonb,'[]'::jsonb)) e
                                WHERE e ~ '^[0-9]+$' AND CAST(e AS integer) = ANY(CAST(:skip AS integer[])))''' if skip and claim_has_bookings else ''
            conflict=db.session.execute(text(f'''SELECT 1 FROM cafe_play_sessions WHERE console_claim=:c {own_claim}
                AND :start < ((COALESCE(ends_at,booking_end,deadline+minutes*interval '1 minute') AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')
                AND ((COALESCE(started_at,created_at) AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata') < :end LIMIT 1'''),dict(c=cid,start=start,end=end,skip=skip)).first()
            if conflict:break
        if not conflict:result.append(row)
    return result


def blocking_start(vendor, console_id, spans, exclude_booking_ids=()):
    """Start (IST) of the first other booking holding this console inside the spans."""
    found=[]
    for start,end in spans:
        at=db.session.execute(text(f'''SELECT d.date+d.start_time FROM VENDOR_{int(vendor)}_DASHBOARD d
            LEFT JOIN bookings b ON b.id=d.book_id
            WHERE d.book_status IN ('current','upcoming') AND NOT (d.book_id = ANY(CAST(:skip AS integer[])))
              AND (d.console_id=:c OR COALESCE(b.squad_details::jsonb->'assigned_console_ids','[]'::jsonb) @> to_jsonb(CAST(:c AS integer)))
              AND d.date+d.start_time<:end AND :start<d.date+d.end_time+
                CASE WHEN d.end_time<=d.start_time THEN interval '1 day' ELSE interval '0 day' END
            ORDER BY 1 LIMIT 1'''),dict(c=int(console_id),start=start,end=end,skip=[int(b) for b in exclude_booking_ids])).scalar()
        if at is not None:found.append(at)
    return min(found) if found else None


def _has_desk_guard(table):
    return db.session.execute(text("SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass(:table) AND tgname='desk_assignment_guard' AND tgenabled<>'D'"),dict(table=table)).first() is not None


def ensure_desk_guard(vendor):
    """Cafes onboarded after sql/20261110_desk_console_assignment.sql have no guard trigger on their
    dashboard table. Install it here (the function is shared) so their linked-console bookings work."""
    table=f"vendor_{int(vendor)}_dashboard"
    if _has_desk_guard(table):return True
    if not db.session.execute(text("SELECT to_regprocedure('desk_guard_assignment()')")).scalar():return False
    if not db.session.execute(text("SELECT to_regclass(:table)"),dict(table=table)).scalar():return False
    db.session.execute(text(f'DROP TRIGGER IF EXISTS desk_assignment_guard ON "{table}"'))
    db.session.execute(text(f'CREATE TRIGGER desk_assignment_guard BEFORE INSERT OR UPDATE ON "{table}" FOR EACH ROW EXECUTE FUNCTION desk_guard_assignment()'))
    return _has_desk_guard(table)


def reserve(vendor,game,definition,spans,quantity,requested=None,exclude_booking_ids=()):
    if not ensure_desk_guard(vendor):raise ValueError("Apply the console-assignment migration for this cafe before booking linked consoles.")
    rows=available(vendor,game,definition,spans,lock=True,exclude_booking_ids=exclude_booking_ids)
    candidates={row['id'] for row in rows}
    ids=requested if requested else [row['id'] for row in rows[:quantity]]
    if not isinstance(ids,list) or len(ids)!=quantity or len(set(ids))!=quantity or any(type(cid) is not int or cid not in candidates for cid in ids):
        if exclude_booking_ids and isinstance(ids,list) and len(ids)==1 and type(ids[0]) is int:
            # Extending a session: say when the next player holds this station.
            at=blocking_start(vendor,ids[0],spans,exclude_booking_ids)
            if at is not None:
                raise ValueError(f"This station is booked by another player from {at.strftime('%I:%M %p').lstrip('0')}.")
        raise ValueError('The selected consoles are unavailable or incompatible. Refresh and choose available consoles.')
    return ids
