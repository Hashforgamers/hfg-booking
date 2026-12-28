from models.booking import Booking, db
from models.availableGame import AvailableGame
from flask_socketio import socketio
from models.slot import Slot
from models.booking import Booking
from db.extensions import db
from datetime import datetime, date
from models.transaction import Transaction
from models.user import User
from models.paymentTransactionMapping import PaymentTransactionMapping
from models.hashWallet import HashWallet
from models.hashWalletTransaction import HashWalletTransaction
from models.passModels import UserPass
from sqlalchemy.orm import joinedload, selectinload
from models.bookingExtraService import BookingExtraService
from models.extraServiceMenuImage import ExtraServiceMenuImage
from models.passModels import CafePass
from models.extraServiceMenu import ExtraServiceMenu
from decimal import Decimal, InvalidOperation
from sqlalchemy import or_
from utils.realtime import emit_booking_event
from flask import current_app, g, has_app_context
from sqlalchemy import text
from typing import Optional
from rq import get_current_job
import uuid


def _compact_slot_date(transaction_date, squad_details):
    """The booked day: the transaction's date, else the date stored on the booking."""
    if transaction_date:
        return transaction_date.isoformat()
    details = squad_details
    if isinstance(details, str):
        try:
            import json
            details = json.loads(details)
        except (ValueError, TypeError):
            details = None
    if isinstance(details, dict):
        value = str(details.get("booked_date") or details.get("book_date") or "").strip()
        if len(value) == 8 and value.isdigit():
            value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
        if len(value) >= 10 and value[4] == "-" and value[7] == "-":
            return value[:10]
    return None


def _cafe_addresses(vendor_ids):
    if not vendor_ids:
        return {}
    try:
        rows = db.session.execute(text("""
            SELECT parent_id, "addressLine1", "addressLine2", state, pincode FROM physical_address
            WHERE parent_type = 'vendor' AND is_active AND parent_id = ANY(:ids) ORDER BY id
        """), {"ids": sorted(vendor_ids)}).all()
    except Exception:
        # The address is extra info: never fail the booking list over it.
        db.session.rollback()
        current_app.logger.exception("Cafe address lookup failed")
        return {}
    return {row[0]: ", ".join(str(part).strip() for part in row[1:] if str(part or "").strip()) for row in rows}


class BookingService:
    socketio = None  # Placeholder for the socketio instance

    @staticmethod
    def set_socketio(socketio_instance):
        BookingService.socketio = socketio_instance  # Set the socketio instance

    @staticmethod
    def get_user_bookings(user_id, limit=120):
        safe_limit = max(1, min(int(limit or 120), 300))
        return db.session.query(Booking)\
        .options(
            joinedload(Booking.slot),
            joinedload(Booking.transaction),
            joinedload(Booking.access_code_entry),
            selectinload(Booking.booking_extra_services)
                .selectinload(BookingExtraService.extra_service_menu)
                .selectinload(ExtraServiceMenu.images)
        )\
        .filter(Booking.user_id == user_id)\
        .order_by(Booking.created_at.desc())\
        .limit(safe_limit)\
        .all()

    @staticmethod
    def get_user_bookings_compact(user_id, limit=120):
        safe_limit = max(1, min(int(limit or 120), 300))
        rows = db.session.execute(text("""
            SELECT
                b.id AS booking_id,
                b.user_id,
                b.status,
                b.booking_mode,
                b.created_at,
                b.updated_at,
                b.custom_start_time,
                b.custom_end_time,
                b.duration_hours,
                ag.id AS game_id,
                ag.vendor_id,
                ag.game_name,
                ag.single_slot_price,
                COALESCE(NULLIF(trim(v.display_name), ''), v.cafe_name) AS cafe_name,
                s.id AS slot_id,
                s.start_time,
                s.end_time,
                tx.booked_date,
                b.squad_details,
                ac.access_code
            FROM bookings b
            LEFT JOIN access_booking_codes ac ON ac.id = b.access_code_id
            LEFT JOIN available_games ag ON ag.id = b.game_id
            LEFT JOIN slots s ON s.id = b.slot_id
            LEFT JOIN LATERAL (
                SELECT t.booked_date
                FROM transactions t
                WHERE t.booking_id = b.id
                -- Food, refunds and fees are dated the day they happened, not the day of play.
                ORDER BY (t.booking_type IN ('additional_meals', 'meal_return', 'extra', 'cancellation_fee',
                                             'no_show_refund', 'no_show_writeoff', 'settlement_waive_off')),
                         t.created_at DESC NULLS LAST, t.id DESC
                LIMIT 1
            ) tx ON TRUE
            LEFT JOIN vendors v ON v.id = ag.vendor_id
            WHERE b.user_id = :user_id
            ORDER BY b.created_at DESC
            LIMIT :limit
        """), {
            "user_id": int(user_id),
            "limit": int(safe_limit),
        }).mappings().all()

        from services import booking_delay_view
        try:
            timing = booking_delay_view.load(rows)
        except Exception:
            # The exact window is extra info: never fail the booking list over it.
            db.session.rollback()
            current_app.logger.exception("Booking window/delay lookup failed")
            timing = {}

        extras = {}
        if rows:
            for extra in db.session.execute(text("""
                SELECT bes.booking_id, m.id, m.name, bes.unit_price, bes.quantity, bes.total_price
                FROM booking_extra_services bes JOIN extra_service_menus m ON m.id = bes.menu_item_id
                WHERE bes.booking_id = ANY(:ids) ORDER BY bes.id
            """), {"ids": [int(row["booking_id"]) for row in rows]}).mappings():
                extras.setdefault(int(extra["booking_id"]), []).append({
                    "id": int(extra["id"]), "name": extra["name"], "price": float(extra["unit_price"] or 0),
                    "quantity": int(extra["quantity"] or 0), "total_price": float(extra["total_price"] or 0),
                    "images": [],
                })

        addresses = _cafe_addresses({int(row["vendor_id"]) for row in rows if row["vendor_id"] is not None})
        payload = []
        for row in rows:
            slot_date = _compact_slot_date(row["booked_date"], row["squad_details"])
            item = {
                "booking_id": int(row["booking_id"]),
                "user_id": int(row["user_id"]),
                "status": row["status"],
                "booking_mode": row["booking_mode"] or "regular",
                "access_code": row["access_code"],
                "book_date": slot_date,
                "slot_date": slot_date,
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
                "extra_services": extras.get(int(row["booking_id"]), []),
                "squad_details": {},
                "squad_members": [],
            }

            if row["slot_id"] is not None:
                item["slot"] = {
                    "slot_id": int(row["slot_id"]),
                    # Never null: the app would print "Mumbai" instead.
                    "location": addresses.get(row["vendor_id"], ""),
                    "gaming_type_id": {
                        "game_id": int(row["game_id"]) if row["game_id"] is not None else None,
                        "vendor_id": int(row["vendor_id"]) if row["vendor_id"] is not None else None,
                        "game_name": row["game_name"],
                        "single_slot_price": row["single_slot_price"],
                        # The app reads a map here, as in the full payload.
                        "cafe_name": {"id": int(row["vendor_id"]), "cafe_name": row["cafe_name"]}
                                     if row["vendor_id"] is not None else None,
                    },
                    "time": {
                        "start_time": str(row["start_time"]) if row["start_time"] else None,
                        "end_time": str(row["end_time"]) if row["end_time"] else None,
                    }
                }

            # Exact play window + staff delay (additive; slot.time is unchanged).
            item.update(timing.get(item["booking_id"]) or booking_delay_view.empty())

            if str(item["booking_mode"]).lower() == "private":
                item["custom_start_time"] = str(row["custom_start_time"]) if row["custom_start_time"] else None
                item["custom_end_time"] = str(row["custom_end_time"]) if row["custom_end_time"] else None
                item["duration_hours"] = float(row["duration_hours"]) if row["duration_hours"] is not None else None

            payload.append(item)

        return payload

    @staticmethod
    def cancel_booking(booking_id):
        booking = Booking.query.get(booking_id)
        if not booking:
            raise ValueError("Booking does not exist.")

        # Release slot availability (if applicable)
        try:
            from controllers.booking_controller import resolve_booking_booked_date, _release_slot_for_booking
            available_game = AvailableGame.query.get(booking.game_id)
            vendor_id = int(available_game.vendor_id) if available_game else None
            booked_date = resolve_booking_booked_date(booking)
            _release_slot_for_booking(booking, vendor_id, booked_date)
        except Exception:
            current_app.logger.warning("BookingService.cancel_booking: slot release failed booking_id=%s", booking_id)

        booking.status = "cancelled"
        db.session.commit()

        # Vendor-scoped so the dashboard-service bridge relays it; it does not
        # listen for booking_updated, only booking_payment_update.
        from utils.realtime import emit_vendor_event
        try:
            vendor_id = int(AvailableGame.query.get(booking.game_id).vendor_id)
        except Exception:
            vendor_id = None
        event = {'booking_id': booking_id, 'bookingId': booking_id, 'status': 'cancelled'}
        # `socketio` imported at module level is the flask_socketio package, not
        # the server: calling .emit on it raised after the cancel had committed.
        server = current_app.extensions.get('socketio')
        emit_vendor_event(server, 'booking_updated', event, vendor_id)
        emit_vendor_event(server, 'booking_payment_update', event, vendor_id)
        return {"message": "Booking cancelled successfully."}

    @staticmethod
    def verifyPayment(payment_id):
        return payment_id == "1234"

    @staticmethod
    def create_booking(
        slot_id: int, 
        game_id: int, 
        user_id: int, 
        socketio, 
        book_date, 
        is_pay_at_cafe: bool = False,
        booking_mode: str = 'regular',  # ✅ NEW PARAMETER
        squad_details: Optional[dict] = None,
        slot_units: int = 1,
        emit_events: bool = True,
        commit: bool = True,
    ):
        """
        Create a booking with specified mode.

        Args:
            booking_mode: 'regular' or 'private' - for tracking/display purposes
                          Both modes follow same slot availability and payment rules
        """
        cid = getattr(g, "cid", None) or str(uuid.uuid4())
        log = current_app.logger

        slot_units = max(1, int(slot_units or 1))

        log.info(
            "create_booking.start cid=%s slot_id=%s game_id=%s user_id=%s book_date=%s "
            "is_pay_at_cafe=%s booking_mode=%s slot_units=%s",
            cid, slot_id, game_id, user_id, book_date, is_pay_at_cafe, booking_mode, slot_units
        )

        # ✅ Validate booking_mode
        if booking_mode not in ['regular', 'private']:
            log.warning(f"Invalid booking_mode '{booking_mode}', defaulting to 'regular'")
            booking_mode = 'regular'

        # STEP 1: Resolve vendor and game meta (BUGFIX: proper unpack)
        try:
            ag_row = db.session.execute(
                text("""
                    SELECT ag.vendor_id, ag.single_slot_price, ag.game_name
                    FROM available_games ag
                    JOIN slots s ON s.gaming_type_id = ag.id
                    WHERE s.id = :slot_id AND ag.id = :game_id
                """),
                {"slot_id": slot_id, "game_id": game_id}
            ).fetchone()
            log.info("create_booking.meta_loaded cid=%s has_ag_row=%s", cid, bool(ag_row))
        except Exception as e:
            log.exception("create_booking.meta_query_failed cid=%s slot_id=%s error=%s", cid, slot_id, e)
            raise

        if not ag_row:
            log.warning("create_booking.no_vendor_for_slot cid=%s slot_id=%s", cid, slot_id)
            raise ValueError("Vendor not found for this slot.")

        # Properly unpack the tuple
        vendor_id = ag_row[0]
        slot_price = ag_row[1]
        game_name = ag_row[2]

        log.info(
            "create_booking.meta_parsed cid=%s vendor_id=%s slot_price=%s game_name=%s mode=%s",
            cid, vendor_id, slot_price, game_name, booking_mode
        )

        # STEP 2A: Lock and read vendor availability row (match schema)
        try:
            vendor_slot_row = db.session.execute(
                text(f"""
                    SELECT available_slot, date
                    FROM VENDOR_{vendor_id}_SLOT
                    WHERE slot_id = :slot_id AND date = :book_date
                    FOR UPDATE
                """),
                {"slot_id": slot_id, "book_date": book_date}
            ).fetchone()
            log.info("create_booking.vendor_slot_locked cid=%s has_row=%s", cid, bool(vendor_slot_row))
        except Exception as e:
            log.exception("create_booking.vendor_slot_query_failed cid=%s vendor_id=%s slot_id=%s error=%s",
                          cid, vendor_id, slot_id, e)
            raise

        if not vendor_slot_row:
            log.warning("create_booking.vendor_slot_missing cid=%s vendor_id=%s slot_id=%s book_date=%s",
                        cid, vendor_id, slot_id, book_date)
            raise ValueError("Slot row not found for this date.")

        available_slot, date_value = vendor_slot_row
        log.info("create_booking.vendor_slot_state cid=%s available_slot=%s date=%s",
                 cid, available_slot, date_value)

        if available_slot is None or int(available_slot) < slot_units:
            log.warning("create_booking.slot_full cid=%s vendor_id=%s slot_id=%s date=%s",
                        cid, vendor_id, slot_id, date_value)
            raise ValueError("Slot is fully booked for this date.")

        # STEP 2B: Fetch time/console metadata from slots table
        try:
            slot_meta = db.session.execute(
                text("""
                    SELECT start_time, end_time, -1 AS console_id
                    FROM slots
                    WHERE id = :slot_id
                """),
                {"slot_id": slot_id}
            ).fetchone()
            log.info("create_booking.slot_meta_loaded cid=%s has_meta=%s", cid, bool(slot_meta))
        except Exception as e:
            log.exception("create_booking.slot_meta_query_failed cid=%s slot_id=%s error=%s", cid, slot_id, e)
            raise

        if not slot_meta:
            log.warning("create_booking.slot_meta_missing cid=%s slot_id=%s", cid, slot_id)
            raise ValueError("Slot metadata missing.")

        start_time, end_time, console_id = slot_meta
        log.info("create_booking.slot_meta cid=%s start=%s end=%s console_id=%s",
                 cid, start_time, end_time, console_id)

        # The slot row is locked: refuse stations that are out of service, and
        # app or website bookings over the number the cafe offers online.
        from services.live_slot_capacity import load_console_holds, out_of_service_units
        from services.online_consoles import has_room
        broken = out_of_service_units(load_console_holds(vendor_id, [game_id]), int(game_id), date_value, start_time, end_time)
        if int(available_slot) - broken < slot_units:
            log.warning("create_booking.out_of_service cid=%s vendor_id=%s slot_id=%s date=%s", cid, vendor_id, slot_id, date_value)
            raise ValueError("The remaining stations are out of service for this slot.")
        if not has_room(vendor_id, game_id, slot_id, date_value, slot_units, squad_details):
            log.info("create_booking.online_limit cid=%s vendor_id=%s slot_id=%s date=%s", cid, vendor_id, slot_id, date_value)
            raise ValueError("Slot is fully booked for this date.")

        # STEP 3: Atomic decrement on vendor slot row
        try:
            from services.slot_capacity import reserve_slot
            remaining = reserve_slot(db.session, vendor_id, slot_id, book_date, slot_units)
            update_res = (remaining,)
            log.info("create_booking.vendor_slot_decrement cid=%s success=%s new_available_slot=%s",
                     cid, bool(update_res), (update_res[0] if update_res else None))
        except Exception as e:
            log.exception("create_booking.vendor_slot_decrement_failed cid=%s vendor_id=%s slot_id=%s error=%s",
                          cid, vendor_id, slot_id, e)
            if commit:
                db.session.rollback()
            raise

        if not update_res:
            if commit:
                db.session.rollback()
            log.warning("create_booking.concurrent_conflict cid=%s vendor_id=%s slot_id=%s date=%s",
                        cid, vendor_id, slot_id, date_value)
            raise ValueError("Concurrent booking conflict. Please retry.")

        # STEP 4: Create booking with booking_mode
        stored_squad_details = None
        if isinstance(squad_details, dict):
            stored_squad_details = dict(squad_details)
        elif squad_details:
            stored_squad_details = {"raw": squad_details}

        stored_squad_details = stored_squad_details or {}
        stored_squad_details['slot_units'] = slot_units

        # Persist the reserved date for every payment method. Confirmation must not change it.
        booked_date_value = None
        if isinstance(book_date, datetime):
            booked_date_value = book_date.date().isoformat()
        elif isinstance(book_date, date):
            booked_date_value = book_date.isoformat()
        elif isinstance(book_date, str) and book_date.strip():
            booked_date_value = book_date.strip()

        if booked_date_value:
            if stored_squad_details is None:
                stored_squad_details = {}
            stored_squad_details["booked_date"] = booked_date_value

        try:
            booking = Booking(
                slot_id=slot_id,
                game_id=game_id,
                user_id=user_id,
                booking_mode=booking_mode,  # ✅ SET THE MODE HERE
                squad_details=stored_squad_details or None,
                status="pending_acceptance" if is_pay_at_cafe else "pending_verified",
                created_at=datetime.utcnow()
            )
            db.session.add(booking)
            db.session.flush()
            bid = booking.id
            log.info(
                "create_booking.booking_created cid=%s bid=%s mode=%s status=%s", 
                cid, bid, booking_mode, booking.status
            )
        except Exception as e:
            if commit:
                db.session.rollback()
            log.exception("create_booking.booking_persist_failed cid=%s vendor_id=%s slot_id=%s error=%s",
                          cid, vendor_id, slot_id, e)
            raise

        # Dashboard creation sends only the final confirmed event after saving.
        if not commit:
            # Desk caller commits capacity, transaction and assignment together.
            return booking

        # STEP 5: Resolve username (non-fatal)
        try:
            user_row = db.session.execute(
                text("SELECT name FROM users WHERE id = :uid"),
                {"uid": user_id}
            ).fetchone()
            username = user_row[0] if user_row else None
            log.info("create_booking.user_loaded cid=%s user_id=%s has_username=%s",
                     cid, user_id, bool(username))
        except Exception as e:
            username = None
            log.exception("create_booking.user_query_failed cid=%s user_id=%s error=%s", cid, user_id, e)

        # STEP 6: Commit DB
        try:
            db.session.commit()
            log.info("create_booking.db_committed cid=%s bid=%s mode=%s", cid, bid, booking_mode)
        except Exception as e:
            if commit:
                db.session.rollback()
            log.exception("create_booking.db_commit_failed cid=%s bid=%s error=%s", cid, bid, e)
            raise

        if not emit_events:
            return booking

        # STEP 7: Emit event (non-fatal) with booking_mode
        try:
            machine_status = "pending_acceptance" if is_pay_at_cafe else "pending_verified"
            log.info("create_booking.emit_prepare cid=%s bid=%s status=%s mode=%s", 
                     cid, bid, machine_status, booking_mode)

            batch_id = None
            if isinstance(stored_squad_details, dict):
                batch_id = stored_squad_details.get("batch_id")

            event_data = {
                "vendor_id": vendor_id,
                "booking_id": bid,
                "slot_id": slot_id,
                "user_id": user_id,
                "username": username,
                "game_id": game_id,
                "game": game_name,
                "consoleType": f"Console-{console_id}" if console_id is not None else None,
                "consoleNumber": str(console_id) if console_id is not None else None,
                "date": date_value,
                "slot_price": slot_price,
                "time": [{"start_time": start_time, "end_time": end_time}],
                "processed_time": [{"start_time": start_time, "end_time": end_time}],
                "status": machine_status,
                "booking_status": "pending_acceptance" if is_pay_at_cafe else "pending_verified",
                "booking_mode": booking_mode,  # ✅ ADD MODE TO EVENT
                "squad_details": squad_details or {},
                "batch_id": batch_id,
                "cid": cid,
            }

            # Emit to vendor room
            emit_booking_event(
                socketio,
                event="booking",
                data=event_data,
                vendor_id=vendor_id
            )

            # Emit to admin dashboard
            emit_booking_event(
                socketio,
                event="booking",
                data=event_data,
                room="dashboard_admin"
            )

            log.info("create_booking.emit_done cid=%s bid=%s mode=%s", cid, bid, booking_mode)
        except Exception as e:
            log.exception("create_booking.emit_failed cid=%s bid=%s error=%s", cid, bid, e)

        log.info("create_booking.success cid=%s bid=%s mode=%s", cid, bid, booking_mode)
        return booking

    @staticmethod
    def release_slot(slot_id, booking_id, book_date):
        """Release an unverified booking once, atomically with its capacity."""
        app = current_app._get_current_object() if has_app_context() else None
        should_push_context = app is None
        if should_push_context:
            from app import create_app
            app = create_app()

        def _run_release():
            try:
                rq_job = get_current_job()
                current_app.logger.info(
                    "release_slot.start booking_id=%s slot_id=%s book_date=%s via_rq=%s rq_job_id=%s",
                    booking_id,
                    slot_id,
                    str(book_date),
                    bool(rq_job),
                    rq_job.id if rq_job else None,
                )
                booking = (Booking.query.filter_by(id=booking_id, slot_id=slot_id)
                           .with_for_update().first())

                if booking and booking.status == "pending_verified":
                    squad_details = booking.squad_details if isinstance(booking.squad_details, dict) else {}
                    from services.slot_capacity import booking_units
                    slot_units = booking_units(squad_details)
                    release_date = squad_details.get('booked_date') or book_date
                    # ✅ Get vendor_id from available_games
                    available_game = db.session.execute(
                        text("SELECT vendor_id FROM available_games WHERE id = (SELECT gaming_type_id FROM slots WHERE id = :slot_id)"),
                        {"slot_id": slot_id}
                    ).fetchone()

                    if not available_game:
                        raise ValueError("Vendor not found for this slot")

                    vendor_id = available_game[0]

                    # ✅ Restore `available_slot` in the table
                    update_query = text(f"""
                        UPDATE VENDOR_{vendor_id}_SLOT
                        SET available_slot = available_slot + :slot_units,
                            is_available = TRUE
                        WHERE slot_id = :slot_id
                        AND date = :book_date;
                    """)
                    updated = db.session.execute(update_query, {"slot_id": slot_id, "book_date": release_date, "slot_units": slot_units})
                    if updated.rowcount != 1:
                        raise ValueError("Expected one vendor slot row for release")
                    booking.status = 'verification_failed'
                    db.session.commit()

                    # ✅ Emit WebSocket event to update slot status
                    socketio = current_app.extensions['socketio']
                    emit_booking_event(socketio, event='booking', data={
                        'vendor_id': vendor_id,
                        'status': 'verification_failed',
                        'slot_id': slot_id,
                        'slot_status': 'available',
                        'booking_id': booking_id,
                        'booking_status': 'verification_failed'
                    }, vendor_id=vendor_id)
                else:
                    current_app.logger.info(
                        "release_slot.skip booking_id=%s slot_id=%s status=%s",
                        booking_id,
                        slot_id,
                        getattr(booking, "status", None),
                    )

            except Exception as e:
                db.session.rollback()
                current_app.logger.error(f"Failed to release slot: {str(e)}")
                raise
            finally:
                db.session.remove()  # Ensure DB session cleanup

        if should_push_context:
            with app.app_context():
                _run_release()
        else:
            _run_release()

    @staticmethod
    def insert_vendor_booking_rows(vendor_id, transactions, bookings, user, game, slots, runtime):
        """Batch dashboard/promo writes in the caller's transaction using loaded data."""
        dashboard_rows, promo_rows = [], []
        booking_by_id = {int(booking.id): booking for booking in bookings}
        for transaction in transactions:
            booking = booking_by_id[int(transaction.booking_id)]
            slot = slots[int(booking.slot_id)]
            meta = runtime[int(booking.id)]
            dashboard_rows.append({
                "username": user.name,
                "user_id": user.id,
                # Flex windows carry their exact times; slot bookings keep the slot window.
                "start_time": meta.get("start_time", slot.start_time),
                "end_time": meta.get("end_time", slot.end_time),
                "date": meta.get("date", transaction.booked_date),
                "book_id": booking.id,
                "game_id": booking.game_id,
                "game_name": game.game_name,
                "console_id": int(meta["console_id"]),
                "book_status": (
                    "current" if meta["dashboard_status"] == "current"
                    else "extra" if booking.status == "extra" else "upcoming"
                ),
            })
            promo_rows.append({
                "booking_id": booking.id,
                "transaction_id": transaction.id,
                "promo_code": "NOPROMO",
                "discount_applied": "0",
                "actual_price": transaction.amount or 0.0,
            })

        if not dashboard_rows:
            return
        vendor_id = int(vendor_id)
        db.session.execute(text(f"""
            INSERT INTO VENDOR_{vendor_id}_DASHBOARD
            (username, user_id, start_time, end_time, date, book_id, game_id, game_name, console_id, book_status)
            VALUES (:username, :user_id, :start_time, :end_time, :date, :book_id, :game_id, :game_name, :console_id, :book_status)
        """), dashboard_rows)
        db.session.execute(text(f"""
            INSERT INTO VENDOR_{vendor_id}_PROMO_DETAIL
            (booking_id, transaction_id, promo_code, discount_applied, actual_price)
            VALUES (:booking_id, :transaction_id, :promo_code, :discount_applied, :actual_price)
        """), promo_rows)

    @staticmethod
    def insert_into_vendor_dashboard_table(trans_id, console_id, status=None, commit=True):
        """Inserts booking and transaction details into the vendor dashboard table."""

        # Fetch required objects
        trans_obj = Transaction.query.filter_by(id=trans_id).first()
        if not trans_obj:
            raise ValueError(f"Transaction with ID {trans_id} not found.")

        user_obj = User.query.filter_by(id=trans_obj.user_id).first()
        book_obj = Booking.query.filter_by(id=trans_obj.booking_id).first()
        slot_obj = Slot.query.filter_by(id=book_obj.slot_id).first()
        available_game_obj = AvailableGame.query.filter_by(id=book_obj.game_id).first()
        if status != None and status == "current":
            book_status = "current"
        elif book_obj.status == "extra":
            book_status = "extra"
        else:
            book_status = "upcoming"

        vendor_id = trans_obj.vendor_id
        table_name = f"VENDOR_{vendor_id}_DASHBOARD"

        # SQL Query for insertion
        sql_insert = text(f"""
            INSERT INTO {table_name} 
            (username, user_id, start_time, end_time, date, book_id, game_id, game_name, console_id, book_status)
            VALUES (:username, :user_id, :start_time, :end_time, :date, :book_id, :game_id, :game_name, :console_id, :book_status)
        """)

        # Execute query with parameter binding
        db.session.execute(sql_insert, {
            "username": user_obj.name,
            "user_id": user_obj.id,
            "start_time": slot_obj.start_time,
            "end_time": slot_obj.end_time,
            "date": trans_obj.booked_date,
            "book_id": trans_obj.booking_id,
            "game_id": book_obj.game_id,
            "game_name": available_game_obj.game_name,
            "console_id": console_id,
            "book_status": book_status
        })

        if commit:
            db.session.commit()
        else:
            db.session.flush()
        current_app.logger.info(f"Inserted transaction {trans_id} into {table_name}")

    @staticmethod
    def insert_into_vendor_promo_table(trans_id, console_id, commit=True):
        """Inserts promo details into the vendor-specific promo table."""

        # Fetch transaction, booking
        trans_obj = Transaction.query.filter_by(id=trans_id).first()
        if not trans_obj:
            raise ValueError(f"Transaction with ID {trans_id} not found.")

        booking_obj = Booking.query.filter_by(id=trans_obj.booking_id).first()
        if not booking_obj:
            raise ValueError(f"Booking with ID {trans_obj.booking_id} not found.")

        # Fetch promo data — assume it's in the transaction metadata or external source
        promo_code = "NOPROMO"
        discount_applied = "0"
        actual_price = trans_obj.amount if trans_obj.amount else 0.0

        if not promo_code or discount_applied is None:
            current_app.logger.warning(f"No promo data found for transaction {trans_id}. Skipping promo insertion.")
            return

        # Compose table name
        vendor_id = trans_obj.vendor_id
        table_name = f"VENDOR_{vendor_id}_PROMO_DETAIL"

        # SQL insert
        sql_insert = text(f"""
            INSERT INTO {table_name} 
            (booking_id, transaction_id, promo_code, discount_applied, actual_price)
            VALUES 
            (:booking_id, :transaction_id, :promo_code, :discount_applied, :actual_price)
        """)

        db.session.execute(sql_insert, {
            "booking_id": trans_obj.booking_id,
            "transaction_id": trans_obj.id,
            "promo_code": promo_code,
            "discount_applied": discount_applied,
            "actual_price": actual_price
        })

        if commit:
            db.session.commit()
        else:
            db.session.flush()
        current_app.logger.info(f"Inserted promo detail for transaction {trans_id} into {table_name}")

    @staticmethod
    def update_dashboard_booking_status(trans_id, vendor_id, new_status):
        """Updates the booking status in the vendor dashboard table for a given transaction."""
        table_name = f"VENDOR_{vendor_id}_DASHBOARD"

        sql_update = text(f"""
            UPDATE {table_name}
            SET book_status = :new_status
            WHERE book_id = (
                SELECT booking_id FROM transactions WHERE id = :trans_id
            )
        """)

        db.session.execute(sql_update, {
            "trans_id": trans_id,
            "new_status": new_status
        })
        db.session.commit()
        current_app.logger.info(f"Updated booking status to '{new_status}' for transaction {trans_id} in {table_name}")

    @staticmethod
    def save_payment_transaction_mapping(booking_id, transaction_id, payment_id):
        if not all([booking_id, transaction_id, payment_id]):
            return  # Skip if any of the values are missing

        mapping = PaymentTransactionMapping(
            booking_id=booking_id,
            transaction_id=transaction_id,
            payment_id=payment_id
        )
        db.session.add(mapping)

    @staticmethod
    def debit_wallet(user_id, booking_id, amount):
        # Hash Wallet stores whole rupees. Never truncate a fractional debit.
        try:
            value = Decimal(str(amount))
            if not value.is_finite() or value <= 0 or value != value.to_integral_value():
                raise ValueError('Hash Wallet requires a positive whole-rupee amount')
        except InvalidOperation:
            raise ValueError('Invalid wallet amount')
        amount = int(value)
        wallet = db.session.query(HashWallet).filter_by(user_id=user_id).populate_existing().with_for_update().first()
        if not wallet or wallet.balance < amount:
            raise ValueError('Insufficient wallet balance')
        wallet.balance -= amount
        db.session.add(HashWalletTransaction(user_id=user_id, amount=-amount,
            type='booking', reference_id=str(booking_id)))

    @staticmethod
    def get_user_pass(user_id, vendor_id, book_date):
        """Return the best valid pass or None."""
        return UserPass.query.join(CafePass).filter(
            UserPass.user_id == user_id,
            UserPass.is_active == True,
            UserPass.valid_to >= book_date,
            CafePass.is_active == True,
            or_(
                CafePass.vendor_id == vendor_id,
                CafePass.vendor_id.is_(None)
            )
        ).order_by(
            CafePass.vendor_id.is_(None).desc()
        ).first()

    @staticmethod
    def get_menu_price(menu_id):
        menu_obj = ExtraServiceMenu.query.filter_by(id=menu_id, is_active=True).first()
        return menu_obj.price if menu_obj else 0
