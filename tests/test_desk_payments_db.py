"""Part payments and payment edits against the real app on a disposable PostgreSQL schema (DESK_TEST_URI)."""
import time as clock
from datetime import datetime, timedelta

import jwt
import pytest

from test_admin_bookings_db import env  # noqa: F401  (fixture)


@pytest.fixture
def desk(env):  # noqa: F811
    from flask import current_app
    now = int(clock.time())

    def headers(vendor=1, **claims):
        token = jwt.encode({"iat": now, "exp": now + 600, "sub": {"id": vendor, "type": "vendor"}, **claims},
                           current_app.config["JWT_SECRET_KEY"], algorithm="HS256")
        return {"Authorization": f"Bearer {token}", "X-Client-Source": "dashboard"}
    env.headers = headers
    env.run("CREATE TABLE cafe_payment_policies(vendor_id int, settings json)")
    env.run("INSERT INTO cafe_staff_shifts(vendor_id,opened_at) VALUES(1, now() AT TIME ZONE 'utc' - interval '1 hour')")
    env.db.session.commit()

    def rows(where="true", **p):
        out = [tuple(r) for r in env.run(f"""SELECT lower(mode_of_payment), amount, booking_type, settlement_status FROM transactions
            WHERE {where} ORDER BY amount DESC, mode_of_payment""", **p)]
        env.db.session.rollback()
        return out
    env.rows = rows
    env.ids = lambda bid: [r[0] for r in env.run("SELECT id FROM transactions WHERE booking_id=:b ORDER BY id", b=bid)]
    env.settle = lambda bid, payments, **b: env.client.post(f"/api/booking/{bid}/settle-pending", headers=headers(), json={
        "payments": payments, "booking_types": ["booking", "extra"], **b})
    env.edit = lambda ids, payments, who=None, vendor=1, **b: env.client.put(
        f"/api/vendor/{vendor}/desk-payments", headers=who or headers(vendor), json={"transaction_ids": ids, "payments": payments, **b})
    env.read = lambda ids, who=None: env.client.get(f"/api/vendor/1/desk-payments?ids={','.join(map(str, ids))}", headers=who or headers())
    return env


def pay(**modes):
    return [{"mode": m, "amount": a} for m, a in modes.items()]


def test_end_session_split_between_cash_and_upi_with_a_discount(desk):
    bid = desk.book(10, paid=518, use="pay_at_cafe", settled="pending")
    assert desk.settle(bid, pay(cash=300, upi=100), waive_off_amount=18).status_code == 409  # ₹100 missing
    assert desk.rows("booking_id=:b", b=bid) == [("pay_at_cafe", 518, "booking", "pending")]
    done = desk.settle(bid, pay(cash=300, upi=200), waive_off_amount=18)
    assert done.status_code == 200 and done.json["financial_summary"]["amount_due"] == 0 and done.json["settled_amount"] == 500
    totals = dict(desk.run("SELECT mode_of_payment, sum(amount) FROM transactions WHERE booking_id=:b GROUP BY 1", b=bid).fetchall())
    assert totals == {"cash": 300, "upi": 200}
    assert len(desk.rows("booking_id=:b AND amount>0", b=bid)) == 2


def test_part_on_credit_is_the_only_part_owed(desk):
    desk.fill("monthly_credit_accounts", id=1, vendor_id=1, user_id=5, credit_limit=1000, outstanding_amount=0, billing_cycle_day=1, is_active=True)
    desk.db.session.commit()
    bid = desk.book(10, paid=500, use="pay_at_cafe", settled="pending")
    assert desk.settle(bid, pay(monthly_credit=300, cash=200)).status_code == 200
    assert desk.rows("booking_id=:b", b=bid) == [("monthly_credit", 300, "booking", "pending"), ("cash", 200, "booking", "completed")]
    assert desk.one("SELECT outstanding_amount FROM monthly_credit_accounts") == 300
    assert desk.one("SELECT amount FROM monthly_credit_ledgers") == 300
    bill = desk.read(desk.ids(bid)[:1] if desk.rows("id=:i", i=desk.ids(bid)[0])[0][0] == "cash" else desk.ids(bid)[1:]).json["payment"]
    assert bill["collected"] == 200 and [p["mode"] for p in bill["payments"]] == ["cash"]  # credit is not editable here


def test_cash_part_needs_an_open_shift(desk):
    desk.run("UPDATE cafe_staff_shifts SET closed_at=now()"); desk.db.session.commit()
    bid = desk.book(10, paid=100, use="pay_at_cafe", settled="pending")
    refused = desk.settle(bid, pay(upi=60, cash=40))
    assert refused.status_code == 409 and refused.json["code"] == "shift_required"
    assert desk.settle(bid, pay(upi=60, card=40)).status_code == 200


def test_edit_changes_method_splits_and_rejoins_without_piling_up_rows(desk):
    bid = desk.book(10, paid=518, use="cash")
    desk.run("UPDATE transactions SET total_with_tax=518, taxable_amount=439, cgst_amount=39.5, sgst_amount=39.5, app_fee_amount=5, created_at=now()"); desk.db.session.commit()
    tx = desk.ids(bid)
    stamp = desk.one("SELECT created_at FROM transactions WHERE id=:i", i=tx[0])
    assert desk.read(tx).json["payment"]["payments"] == [{"mode": "cash", "label": "Cash", "amount": 518}]
    saved = desk.edit(tx, pay(cash=300, upi=218), reason="Paid part by UPI", expected_collected=518)
    assert saved.status_code == 200 and saved.json["changed"]
    assert sorted((p["mode"], p["amount"]) for p in saved.json["payment"]["payments"]) == [("cash", 300), ("upi", 218)]
    sums = desk.run("SELECT sum(amount),sum(total_with_tax),round(sum(taxable_amount)::numeric,2),round(sum(cgst_amount)::numeric,2),round(sum(app_fee_amount)::numeric,2),count(distinct created_at),min(created_at) FROM transactions").first()
    assert tuple(map(float, sums[:5])) == (518, 518, 439, 39.5, 5) and sums[5:] == (1, stamp)
    desk.db.session.rollback()
    assert desk.edit(saved.json["payment"]["transaction_ids"], pay(card=100, upi=418)).status_code == 200
    assert len(desk.ids(bid)) == 2
    assert desk.edit(tx, pay(upi=518)).status_code == 200
    assert desk.rows("booking_id=:b", b=bid) == [("upi", 518, "booking", "completed")] and desk.ids(bid) == tx
    history = desk.read(tx).json["payment"]["history"]
    assert [(h["from"], h["to"]) for h in history][-1] == ("Cash ₹518", "Cash ₹300 + UPI ₹218") and len(history) == 3
    assert any(e[0] == "booking_payment_update" for e in desk.events)


def test_edit_the_amount_collected_as_a_discount_and_put_it_back(desk):
    bid = desk.book(10, paid=518, use="cash"); tx = desk.ids(bid)
    assert desk.edit(tx, pay(cash=500)).status_code == 409
    assert desk.edit(tx, pay(cash=500), discount=18).json["payment"]["collected"] == 500
    assert desk.rows("booking_id=:b", b=bid) == [("cash", 518, "booking", "completed"), ("cash", -18, "settlement_waive_off", "completed")]
    assert desk.edit(tx, pay(cash=100, upi=400)).json["payment"]["discount"] == 18
    assert desk.edit(tx, pay(upi=518), discount=0).status_code == 200
    assert desk.rows("booking_id=:b", b=bid) == [("upi", 518, "booking", "completed")]
    assert desk.edit(tx, pay(upi=1), discount=518).status_code == 400


def test_prepaid_and_later_payment_keep_their_own_time(desk):
    bid = desk.book(10, paid=300, use="upi")
    desk.run("UPDATE transactions SET created_at=now() - interval '3 hours'")
    desk.fill("transactions", booking_id=bid, vendor_id=1, user_id=5, booked_date=desk.tomorrow, booking_date=desk.tomorrow, user_name="Asha Rao",
              amount=100, original_amount=100, mode_of_payment="cash", payment_use_case="cash", booking_type="extra", settlement_status="completed", source_channel="dashboard", created_at=datetime.utcnow())
    desk.db.session.commit()
    assert desk.edit(desk.ids(bid), pay(cash=150, upi=250)).status_code == 200
    assert desk.rows("booking_id=:b AND booking_type='extra'", b=bid) == [("cash", 100, "extra", "completed")]


def test_what_cannot_be_edited(desk):
    online = desk.ids(desk.book(10, use="payment_gateway"))
    unpaid = desk.ids(desk.book(11, use="pay_at_cafe", settled="pending"))
    mine = desk.ids(desk.book(12, use="cash"))
    theirs = desk.ids(desk.book(10, vendor=2, use="cash"))
    for ids in (online, unpaid):
        assert desk.edit(ids, pay(cash=100)).status_code == 409
    assert desk.edit(theirs, pay(upi=100)).status_code == 404 and desk.edit(mine + theirs, pay(upi=100)).status_code == 404
    assert desk.edit(mine, pay(upi=100), who=desk.headers(2)).status_code == 403
    assert desk.edit(mine, pay(upi=100), expected_collected=90).status_code == 409
    for bad in ([], [{"mode": "cash", "amount": -1}], [{"mode": "monthly_credit", "amount": 100}], [{"mode": "cash", "amount": "x"}], "cash"):
        assert desk.edit(mine, bad).status_code == 400
    assert desk.client.put("/api/vendor/1/desk-payments", json={}).status_code == 401
    desk.run("CREATE TABLE cafe_staff_sessions(jti text, closed_at timestamp, expires_at timestamp)")
    desk.run("INSERT INTO cafe_staff_sessions VALUES('a',NULL,now()+interval '1 day')"); desk.db.session.commit()
    staff = lambda *p: desk.headers(scope="vendor_access", vendor_id=1, jti="a", staff={"id": 3, "name": "Asha", "permissions": list(p)})
    assert desk.edit(mine, pay(upi=100), who=staff("booking.manage", "transactions.view")).status_code == 403
    assert desk.edit(mine, pay(upi=100), who=staff("wallet.refund")).status_code == 200
    assert desk.one("SELECT actor_name FROM cafe_activity_audit WHERE action='payment.edited'") == "Asha"


def test_walk_in_food_sale_can_be_split_but_not_discounted(desk):
    # Production refuses a payment without a gamer unless it is an import or a food-only sale.
    desk.run("ALTER TABLE transactions ALTER COLUMN user_id DROP NOT NULL")
    desk.run("""ALTER TABLE transactions ADD CONSTRAINT transactions_import_player CHECK (user_id IS NOT NULL OR (booking_id IS NULL
        AND (source_channel IS NOT DISTINCT FROM 'excel_import' OR booking_type IN ('meals_only','meal_return'))))""")
    desk.fill("transactions", id=900, vendor_id=1, user_id=None, booking_id=None, user_name="Walk-in customer", amount=179, original_amount=179,
              meals_amount=179, total_with_tax=179, mode_of_payment="cash", payment_use_case="cash", booking_type="meals_only",
              settlement_status="completed", source_channel="dashboard")
    desk.db.session.commit()
    assert "food-only" in desk.read([900]).json["payment"]["discount_locked"]
    assert desk.edit([900], pay(cash=170), discount=9).status_code == 409
    done = desk.edit([900], pay(cash=100, upi=79))
    assert done.status_code == 200, done.json
    assert desk.rows("booking_id IS NULL") == [("cash", 100, "meals_only", "completed"), ("upi", 79, "meals_only", "completed")]


def test_split_booking_is_refunded_the_way_it_was_paid(desk):
    bid = desk.book(10, paid=500, use="cash")
    assert desk.edit(desk.ids(bid), pay(cash=300, upi=200)).status_code == 200
    assert desk.discard([bid], refund="refund").status_code == 200
    assert sorted(r[:2] for r in desk.rows("booking_id=:b AND amount<0", b=bid)) == [("cash", -300), ("upi", -200)]
    ids = desk.ids(bid)[:1]
    locked = desk.read(ids).json["payment"]
    assert locked["discount_locked"] and desk.edit(ids, pay(cash=100), discount=400).status_code == 409


def test_closed_shift_is_pointed_out(desk):
    bid = desk.book(10, use="cash"); desk.run("UPDATE transactions SET created_at=now() AT TIME ZONE 'utc'"); desk.db.session.commit()
    assert desk.read(desk.ids(bid)).json["payment"]["shift_closed"] is False
    desk.run("UPDATE cafe_staff_shifts SET closed_at=now() AT TIME ZONE 'utc' + interval '1 minute'"); desk.db.session.commit()
    assert desk.read(desk.ids(bid)).json["payment"]["shift_closed"] is True


def test_parts_fit_the_bill():
    from services.desk_payments import PaymentError, fit
    assert fit({"cash": 30000, "upi": 21800}, 51800) == {"cash": 30000, "upi": 21800}
    assert fit({"cash": 30000, "upi": 21780}, 51800) == {"cash": 30020, "upi": 21780}
    assert fit({"cash": 5000, "upi": 5000}, 11800, 10000) == {"cash": 5900, "upi": 5900}  # GST added on top
    with pytest.raises(PaymentError):
        fit({"cash": 5000}, 11800)


def test_food_and_discounts_after_midnight_keep_the_day_played(desk):
    """Until 5:30 AM here it is still yesterday in UTC; the bill must not split over two days."""
    bid = desk.book(10, paid=300, use="cash")
    played = desk.run("SELECT booked_date FROM transactions WHERE booking_id=:b", b=bid).scalar()
    vendor = desk.run("SELECT vendor_id FROM transactions WHERE booking_id=:b", b=bid).scalar()
    desk.run("INSERT INTO extra_service_categories(id,vendor_id,name,is_active) VALUES(901,:v,'Drinks',true)", v=vendor)
    desk.run("INSERT INTO extra_service_menus(id,category_id,name,price,is_active,stock_unit,low_stock_threshold) VALUES(902,901,'Water',10,true,'units',5)")
    desk.db.session.commit()
    res = desk.client.post(f"/api/booking/{bid}/add-meals", headers=desk.headers(),
                           json={"meals": [{"menu_item_id": 902, "quantity": 2}], "settle_on_release": True})
    assert res.status_code == 200, res.json
    done = desk.settle(bid, pay(cash=15), waive_off_amount=5, booking_types=["additional_meals"])
    assert done.status_code == 200, done.json
    days = desk.run("SELECT booking_type, booked_date FROM transactions WHERE booking_id=:b", b=bid).all()
    desk.db.session.rollback()
    assert {kind for kind, _ in days} == {"booking", "additional_meals", "settlement_waive_off"}
    assert {day for _, day in days} == {played}
