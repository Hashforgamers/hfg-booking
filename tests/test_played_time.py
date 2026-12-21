from datetime import date, datetime, time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services import played_time as pt
from services.overtime_quote import OvertimeError

DAY = date(2026, 12, 21)


def tx(id, amount, booking_type="pay_at_cafe", status="pending", meals=0.0, total_with_tax=0.0, **extra):
    return SimpleNamespace(id=id, amount=amount, booking_type=booking_type, settlement_status=status,
                           meals_amount=meals, base_amount=amount - meals, total_with_tax=total_with_tax,
                           discounted_amount=0.0, taxable_amount=extra.get("taxable", 0.0),
                           cgst_amount=extra.get("cgst", 0.0), sgst_amount=extra.get("sgst", 0.0),
                           igst_amount=0.0, app_fee_amount=0.0)


def session_for(start, end):
    s = MagicMock()
    s.execute.return_value.mappings.return_value.first.return_value = {"date": DAY, "start_time": start, "end_time": end}
    return s


def booking(id=1, details=None):
    return SimpleNamespace(id=id, squad_details=details or {})


def test_two_hour_slot_left_after_45_minutes_pays_for_45_minutes():
    rows = [tx(10, 200.0)]
    q = pt.quote(session_for(time(13, 0), time(15, 0)), 7, booking(), rows,
                 played_until=datetime(2026, 12, 21, 13, 45), now=datetime(2026, 12, 21, 13, 46))
    assert q["ended_early"] and q["played_seconds"] == 45 * 60
    assert q["charge"] == 75 and q["unplayed_credit"] == 125


def test_hourly_slots_chain_next_slot_costs_nothing():
    played_until = datetime(2026, 12, 21, 13, 45)
    now = datetime(2026, 12, 21, 13, 46)
    first = pt.quote(session_for(time(13, 0), time(14, 0)), 7, booking(1), [tx(10, 100.0)], played_until, now)
    second = pt.quote(session_for(time(14, 0), time(15, 0)), 7, booking(2), [tx(11, 100.0)], played_until, now)
    assert first["charge"] == 75 and second["charge"] == 0


def test_charge_is_whole_rupees_rounded_up():
    q = pt.quote(session_for(time(13, 0), time(14, 0)), 7, booking(), [tx(10, 99.0)],
                 datetime(2026, 12, 21, 13, 10), datetime(2026, 12, 21, 13, 11))
    assert q["charge"] == 17  # 16.5 -> 17


def test_meals_sold_with_the_slot_are_kept_in_full():
    q = pt.quote(session_for(time(13, 0), time(15, 0)), 7, booking(), [tx(10, 250.0, meals=50.0)],
                 datetime(2026, 12, 21, 14, 0), datetime(2026, 12, 21, 14, 1))
    assert q["charge"] == 150  # half of 200 time + 50 meals


def test_paid_rows_and_extra_time_are_not_touched():
    rows = [tx(10, 200.0, status="completed"), tx(11, 40.0, booking_type="extra")]
    q = pt.quote(session_for(time(13, 0), time(15, 0)), 7, booking(), rows,
                 datetime(2026, 12, 21, 13, 30), datetime(2026, 12, 21, 13, 31))
    assert q["items"] == [] and q["charge"] == 0


def test_full_session_or_overtime_charges_the_booked_price():
    q = pt.quote(session_for(time(13, 0), time(15, 0)), 7, booking(), [tx(10, 200.0)],
                 None, datetime(2026, 12, 21, 15, 30))
    assert not q["ended_early"] and q["charge"] == 200


def test_released_console_time_is_used_when_paying_later():
    b = booking(details={"released_at": "2026-12-21T13:45:00"})
    q = pt.quote(session_for(time(13, 0), time(15, 0)), 7, b, [tx(10, 200.0)], None, datetime(2026, 12, 21, 18, 0))
    assert q["charge"] == 75


def test_future_end_is_rejected():
    with pytest.raises(OvertimeError):
        pt.quote(session_for(time(13, 0), time(15, 0)), 7, booking(), [tx(10, 200.0)],
                 datetime(2026, 12, 21, 14, 30), datetime(2026, 12, 21, 13, 30))


def test_apply_scales_the_row_with_its_tax_and_runs_once():
    row = tx(10, 200.0, total_with_tax=236.0, taxable=200.0, cgst=18.0, sgst=18.0)
    b = booking()
    s = session_for(time(13, 0), time(15, 0))
    played, now = datetime(2026, 12, 21, 13, 45), datetime(2026, 12, 21, 13, 46)
    pt.apply(s, 7, b, [row], played, now)
    assert row.total_with_tax == 89  # ceil(236 * 0.375 = 88.5)
    assert row.amount == pytest.approx(75.42, abs=0.01)
    assert row.cgst_amount == pytest.approx(6.79, abs=0.01)
    assert b.squad_details["played_time_billing"]["charge"] == 89
    again = pt.apply(s, 7, b, [row], played, now)
    assert again["already_applied"] and row.total_with_tax == 89
