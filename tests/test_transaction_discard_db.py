"""Owner discards a transaction, against the real app on a disposable PostgreSQL schema (DESK_TEST_URI)."""
import pytest

from test_admin_bookings_db import env  # noqa: F401  (fixture)
from test_desk_payments_db import desk, pay  # noqa: F401  (fixture)

URL = "/api/vendor/1/desk-payments/discard"


@pytest.fixture
def owner(desk):  # noqa: F811
    desk.run("CREATE TABLE cafe_staff_sessions(jti text, closed_at timestamp, expires_at timestamp)")
    desk.run("INSERT INTO cafe_staff_sessions VALUES('a',NULL,now()+interval '1 day')")
    desk.db.session.commit()
    desk.as_role = lambda role, vendor=1: desk.headers(vendor, scope="vendor_access", vendor_id=vendor, jti="a", staff={
        "id": 7, "name": "Bina", "role": role, "permissions": ["wallet.refund", "transactions.view"]})
    desk.see = lambda ids, who=None: desk.client.get(f"{URL}?ids={','.join(map(str, ids))}", headers=who or desk.as_role("owner"))

    def remove(ids, amount, reason="Test entry", who=None):
        return desk.client.post(URL, headers=who or desk.as_role("owner"),
                                json={"transaction_ids": ids, "expected_amount": amount, "reason": reason})
    desk.remove = remove

    def over(hour, **k):
        bid = desk.book(hour, **k)
        desk.run("UPDATE vendor_1_dashboard SET book_status='completed' WHERE book_id=:b", b=bid)
        desk.db.session.commit()
        return bid
    desk.over = over
    return desk


def test_owner_discards_the_whole_bill_with_a_record(owner):
    bid = owner.over(10, paid=518, use="cash")
    other = owner.over(11, paid=100, use="cash")
    owner.edit(owner.ids(bid), pay(cash=300, upi=200), discount=18)
    ids = owner.ids(bid)
    assert len(ids) == 3
    # Any one row stands for the booking.
    seen = owner.see(ids[:1]).json["bill"]
    assert seen["amount"] == 500 and seen["blocked"] is None and sorted(seen["transaction_ids"]) == ids
    done = owner.remove(ids[:1], 500, "  Duplicate   entry ")
    assert done.status_code == 200, done.json
    assert owner.ids(bid) == [] and owner.rows() == [("cash", 100, "booking", "completed")] and owner.ids(other)
    record = owner.one("SELECT details FROM cafe_activity_audit WHERE action='payment.discarded'")
    assert record["reason"] == "Duplicate entry" and record["amount"] == 50000 and record["booking_id"] == bid
    assert [r["id"] for r in record["rows"]["transactions"]] == ids and record["rows"]["transactions"][0]["user_name"] == "Asha Rao"
    assert owner.one("SELECT actor_name FROM cafe_activity_audit WHERE action='payment.discarded'") == "Bina"
    assert owner.events[-1][0] == "booking_payment_update" and owner.events[-1][1]["status"] == "discarded"
    assert owner.remove(ids, 500).status_code == 404  # already gone
    # The saved copy is enough to put the rows back.
    owner.run("""INSERT INTO transactions SELECT r.* FROM cafe_activity_audit a,
        json_populate_recordset(NULL::transactions, a.details->'rows'->'transactions') r WHERE a.action='payment.discarded'""")
    assert owner.ids(bid) == ids


def test_only_the_owner_and_only_with_a_reason(owner):
    ids = owner.ids(owner.over(10, use="cash"))
    for role in ("manager", "staff"):
        assert owner.see(ids, owner.as_role(role)).status_code == 403
        assert owner.remove(ids, 100, who=owner.as_role(role)).status_code == 403
    assert owner.remove(ids, 100, who=owner.headers()).status_code == 403  # the shared cafe login
    assert owner.remove(ids, 100, who=owner.as_role("owner", 2)).status_code == 403
    assert owner.client.post(URL, json={}).status_code == 401
    for reason in ("", "  ", "x", None):
        assert owner.remove(ids, 100, reason).status_code == 400
    assert owner.remove(ids, 90).status_code == 409 and owner.remove(ids, None).status_code == 400
    theirs = owner.ids(owner.book(10, vendor=2, use="cash"))
    assert owner.remove(theirs, 100).status_code == 404 and owner.remove(ids + theirs, 200).status_code == 404
    more = owner.ids(owner.over(11, use="cash"))
    assert owner.remove(ids + more, 200).status_code == 400
    assert len(owner.rows()) == 3 and not owner.one("SELECT count(*) FROM cafe_activity_audit")


def test_what_cannot_be_discarded(owner):
    online = owner.ids(owner.over(10, use="payment_gateway"))
    coming = owner.ids(owner.book(11, use="cash"))
    playing = owner.ids(owner.book(12, use="cash", desk="current"))
    for ids, words in ((online, "online"), (coming, "not over yet"), (playing, "not over yet")):
        assert words in owner.see(ids).json["bill"]["blocked"]
        refused = owner.remove(ids, 100)
        assert refused.status_code == 409 and words in refused.json["error"]
    assert len(owner.rows()) == 3
    # An unpaid bill of a finished session, and a cancelled booking, can go.
    unpaid = owner.ids(owner.over(13, use="pay_at_cafe", settled="pending"))
    assert owner.remove(unpaid, 100).status_code == 200
    owner.run("UPDATE bookings SET status='cancelled' WHERE id=(SELECT booking_id FROM transactions WHERE id=:i)", i=coming[0]); owner.db.session.commit()
    assert owner.remove(coming, 100).status_code == 200


def test_credit_comes_off_the_balance_unless_it_was_paid_back(owner):
    owner.fill("monthly_credit_accounts", id=1, vendor_id=1, user_id=5, credit_limit=1000, outstanding_amount=50, billing_cycle_day=1, is_active=True)
    owner.db.session.commit()
    bid = owner.over(10, paid=500, use="pay_at_cafe", settled="pending")
    assert owner.settle(bid, pay(monthly_credit=300, cash=200)).status_code == 200
    owner.run("UPDATE vendor_1_dashboard SET book_status='completed'"); owner.db.session.commit()
    ids = owner.ids(bid)
    assert "₹300" in owner.see(ids).json["bill"]["notes"][0]
    owner.run("UPDATE monthly_credit_accounts SET outstanding_amount=100"); owner.db.session.commit()
    assert "credit" in owner.remove(ids, 500).json["error"]
    owner.run("UPDATE monthly_credit_accounts SET outstanding_amount=350"); owner.db.session.commit()
    done = owner.remove(ids, 500)
    assert done.status_code == 200, done.json
    assert owner.one("SELECT outstanding_amount FROM monthly_credit_accounts") == 50
    assert [tuple(r) for r in owner.run("SELECT entry_type, amount, transaction_id FROM monthly_credit_ledgers ORDER BY id")] == [
        ("charge", 300, None), ("adjustment", -300, None)]


def test_food_sale_goes_with_its_items_and_returns(owner):
    owner.run("""CREATE TABLE desk_meal_sales(id bigserial PRIMARY KEY, vendor_id int, transaction_id int NOT NULL UNIQUE REFERENCES transactions(id),
        items jsonb, total int, mode_of_payment text)""")
    owner.run("""CREATE TABLE meal_returns(id bigserial PRIMARY KEY, vendor_id int, booking_id int, meal_sale_id bigint REFERENCES desk_meal_sales(id),
        refund_transaction_id int REFERENCES transactions(id), refunded int, CHECK (booking_id IS NOT NULL OR meal_sale_id IS NOT NULL))""")
    for tx, amount, kind in ((900, 179, "meals_only"), (901, -40, "meal_return"), (902, 60, "meals_only")):
        owner.fill("transactions", id=tx, vendor_id=1, user_id=5, booking_id=None, user_name="Walk-in", amount=amount, original_amount=amount,
                   meals_amount=amount, total_with_tax=amount, mode_of_payment="cash", payment_use_case="cash", booking_type=kind,
                   settlement_status="completed", source_channel="dashboard")
    owner.run("INSERT INTO desk_meal_sales(id,vendor_id,transaction_id,items,total) VALUES(1,1,900,'[]',179),(2,1,902,'[]',60)")
    owner.run("INSERT INTO meal_returns(vendor_id,meal_sale_id,refund_transaction_id,refunded) VALUES(1,1,901,40)")
    owner.db.session.commit()
    assert owner.edit([900], pay(cash=100, upi=79)).status_code == 200
    # Starting from the sale or from the money handed back is the same bill.
    for start in (900, 901):
        assert owner.see([start]).json["bill"]["amount"] == 139
    bill = owner.see([900]).json["bill"]
    assert "₹179 was charged and ₹40 handed back" in bill["notes"][0] and "stock" in bill["notes"][1]
    assert owner.remove([900, 902], 199).status_code == 400  # another customer's sale
    # The page sends back every row the preview listed: the sale, its split part and the refund.
    assert len(bill["transaction_ids"]) == 3
    done = owner.remove(bill["transaction_ids"], bill["amount"])
    assert done.status_code == 200, done.json
    assert owner.rows() == [("cash", 60, "meals_only", "completed")]
    assert owner.one("SELECT count(*) FROM desk_meal_sales") == 1 and owner.one("SELECT count(*) FROM meal_returns") == 0
    kept = owner.one("SELECT details->'rows' FROM cafe_activity_audit WHERE action='payment.discarded'")
    assert len(kept["transactions"]) == 3 and len(kept["desk_meal_sales"]) == 1 and len(kept["meal_returns"]) == 1


def test_nothing_is_removed_without_the_activity_log(owner):
    ids = owner.ids(owner.over(10, use="cash"))
    owner.run("DROP TABLE cafe_activity_audit"); owner.db.session.commit()
    assert owner.remove(ids, 100).status_code == 503 and owner.ids(owner.one("SELECT booking_id FROM transactions")) == ids


def test_fully_returned_sale_comes_to_zero_and_can_be_discarded(owner):
    owner.run("""CREATE TABLE desk_meal_sales(id bigserial PRIMARY KEY, vendor_id int, transaction_id int NOT NULL UNIQUE REFERENCES transactions(id),
        items jsonb)""")
    owner.run("""CREATE TABLE meal_returns(id bigserial PRIMARY KEY, booking_id int, meal_sale_id bigint REFERENCES desk_meal_sales(id),
        refund_transaction_id int REFERENCES transactions(id))""")
    for tx, amount, kind in ((900, 20, "meals_only"), (901, -20, "meal_return")):
        owner.fill("transactions", id=tx, vendor_id=1, user_id=5, booking_id=None, user_name="Walk-in customer", amount=amount, original_amount=amount,
                   meals_amount=amount, total_with_tax=amount, mode_of_payment="cash", payment_use_case="cash", booking_type=kind,
                   settlement_status="completed", source_channel="dashboard")
    owner.run("INSERT INTO desk_meal_sales(id,vendor_id,transaction_id,items) VALUES(1,1,900,CAST(:i AS jsonb))", i='[{"name": "7up", "quantity": 1}]')
    owner.run("INSERT INTO meal_returns(meal_sale_id,refund_transaction_id) VALUES(1,901)")
    owner.db.session.commit()
    bill = owner.see([901]).json["bill"]
    assert bill["amount"] == 0 and sorted(bill["transaction_ids"]) == [900, 901]
    done = owner.remove(bill["transaction_ids"], bill["amount"])
    assert done.status_code == 200, done.json
    assert owner.rows() == []
    listed = owner.client.get(URL + "ed", headers=owner.as_role("owner")).json["items"][0]
    assert listed["items"] == [{"name": "7up", "quantity": 1}] and [c["type"] for c in listed["charges"]] == ["meals_only", "meal_return"]


def test_owner_sees_every_discarded_entry(owner):
    look = lambda who=None, **q: owner.client.get(URL + "ed", headers=who or owner.as_role("owner"), query_string=q)
    assert look().json["items"] == []
    first, second = owner.over(10, paid=518, use="cash"), owner.over(11, paid=100, use="upi")
    owner.edit(owner.ids(first), pay(cash=300, upi=200), discount=18)
    owner.run("UPDATE transactions SET booking_date='2026-12-23', booking_time='18:43:00' WHERE booking_id=:b", b=first); owner.db.session.commit()
    assert owner.remove(owner.ids(first), 500, "Duplicate entry: 100% same").status_code == 200
    assert owner.remove(owner.ids(second), 100).status_code == 200
    got = look().json
    assert got["total"] == 2 and got["total_amount"] == 600 and [i["booking_id"] for i in got["items"]] == [second, first]
    entry = got["items"][1]
    assert (entry["customer"], entry["discarded_by"], entry["reason"], entry["amount"]) == ("Asha Rao", "Bina", "Duplicate entry: 100% same", 500)
    assert entry["taken_at"] == "2026-12-23T18:43:00Z" and entry["discarded_at"].endswith("Z")
    assert sorted(c["amount"] for c in entry["charges"]) == [-18, 200, 318] and sum(c["part"] for c in entry["charges"]) >= 1
    for q, count in (("asha", 2), ("duplicate", 1), ("100% same", 1), ("%", 1), ("_", 0), ("bina", 2), ("nobody", 0), (f"#{second}", None)):
        found = look(q=q).json
        assert found["total"] == count if count is not None else second in [i["booking_id"] for i in found["items"]], q
    assert look(page=2).json["items"] == [] and look(page="x").status_code == 200
    for role in ("manager", "staff"):
        assert look(owner.as_role(role)).status_code == 403
    assert look(owner.headers()).status_code == 403 and look(owner.as_role("owner", 2)).status_code == 403


def _snapshot(owner, *tables):
    return {t: owner.one(f"SELECT json_agg(row_to_json(x) ORDER BY x.id) FROM {t} x") for t in tables}


@pytest.fixture
def back(owner):
    listed = lambda: owner.client.get(URL + "ed", headers=owner.as_role("owner")).json["items"]
    owner.listed = listed
    owner.back = lambda entry=None, who=None, vendor=1: owner.client.post(
        f"/api/vendor/{vendor}/desk-payments/discarded/{entry or listed()[0]['id']}/restore", headers=who or owner.as_role("owner", vendor))
    return owner


def test_owner_adds_a_discarded_bill_back_as_it_was(back):
    bid = back.over(10, paid=518, use="cash")
    back.edit(back.ids(bid), pay(cash=300, upi=200), discount=18)
    before = _snapshot(back, "transactions")
    assert back.remove(back.ids(bid), 500).status_code == 200
    entry = back.listed()[0]["id"]
    for who in (back.as_role("manager"), back.as_role("staff"), back.headers()):
        assert back.back(entry, who).status_code == 403
    assert back.back(entry, vendor=2).status_code == 404 and back.back(999999).status_code == 404
    assert back.ids(bid) == []
    done = back.back(entry)
    assert done.status_code == 200, done.json
    assert done.json["bill"]["amount"] == 500 and done.json["bill"]["booking_id"] == bid
    assert _snapshot(back, "transactions") == before and back.listed() == []
    assert back.events[-1][1]["status"] == "restored"
    record = back.one("SELECT details FROM cafe_activity_audit WHERE action='payment.restored'")
    assert record["discard_id"] == entry and record["amount"] == 50000 and "rows" not in record
    assert back.back(entry).status_code == 409 and _snapshot(back, "transactions") == before  # a second tap
    # It can be discarded and added back again.
    assert back.remove(back.ids(bid), 500).status_code == 200 and len(back.listed()) == 1
    assert back.back().status_code == 200 and _snapshot(back, "transactions") == before
    # New payments still get a free id.
    assert back.over(11, use="cash")


def test_not_added_back_over_a_newer_payment(back):
    bid = back.over(10, use="cash")
    assert back.remove(back.ids(bid), 100).status_code == 200
    back.fill("transactions", id=950, vendor_id=1, user_id=5, booking_id=bid, user_name="Asha Rao", amount=100, original_amount=100,
              total_with_tax=100, mode_of_payment="upi", payment_use_case="upi", booking_type="booking", settlement_status="completed", source_channel="dashboard")
    back.db.session.commit()
    refused = back.back()
    assert refused.status_code == 409 and "newer payment" in refused.json["error"]
    assert back.ids(bid) == [950] and len(back.listed()) == 1


def test_adding_back_puts_the_credit_on_again(back):
    back.fill("monthly_credit_accounts", id=1, vendor_id=1, user_id=5, credit_limit=1000, outstanding_amount=50, billing_cycle_day=1, is_active=True)
    back.db.session.commit()
    bid = back.over(10, paid=500, use="pay_at_cafe", settled="pending")
    assert back.settle(bid, pay(monthly_credit=300, cash=200)).status_code == 200
    back.run("UPDATE vendor_1_dashboard SET book_status='completed'"); back.db.session.commit()
    before, owed = _snapshot(back, "transactions"), lambda: back.one("SELECT outstanding_amount FROM monthly_credit_accounts")
    linked = back.one("SELECT transaction_id FROM monthly_credit_ledgers")
    for _ in range(2):  # and the bill can still be discarded afterwards
        assert back.remove(back.ids(bid), 500).status_code == 200 and owed() == 50
        done = back.back()
        assert done.status_code == 200, done.json
        assert done.json["bill"]["credit"] == 300 and owed() == 350 and _snapshot(back, "transactions") == before
        assert back.one("SELECT transaction_id FROM monthly_credit_ledgers WHERE entry_type='charge'") == linked
    assert back.one("SELECT sum(amount) FROM monthly_credit_ledgers") == 300
    # A bill discarded before the correction's id was saved is matched by its moment and wording.
    assert back.remove(back.ids(bid), 500, "Older discard").status_code == 200
    back.run("""UPDATE cafe_activity_audit SET details=(details::jsonb #- '{rows,credit_correction}' #- '{rows,credit_links}' #- '{rows,refund_links}')::json
        WHERE details->>'reason'='Older discard'"""); back.db.session.commit()
    assert back.back().json["bill"]["credit"] == 300 and owed() == 350 and _snapshot(back, "transactions") == before
    back.run("UPDATE monthly_credit_ledgers SET transaction_id=:t WHERE entry_type='charge'", t=linked); back.db.session.commit()
    assert back.remove(back.ids(bid), 500).status_code == 200
    back.run("DELETE FROM monthly_credit_ledgers WHERE entry_type='adjustment'"); back.db.session.commit()
    assert back.back().status_code == 409 and back.ids(bid) == [] and owed() == 50


def test_food_sale_comes_back_with_its_items_and_returns(back):
    back.run("""CREATE TABLE desk_meal_sales(id bigserial PRIMARY KEY, vendor_id int, transaction_id int NOT NULL UNIQUE REFERENCES transactions(id),
        items jsonb, idempotency_key text UNIQUE)""")
    back.run("""CREATE TABLE meal_returns(id bigserial PRIMARY KEY, booking_id int, meal_sale_id bigint REFERENCES desk_meal_sales(id),
        refund_transaction_id int REFERENCES transactions(id), created_at timestamptz DEFAULT now())""")
    for tx, amount, kind in ((900, 20, "meals_only"), (901, -20, "meal_return")):
        back.fill("transactions", id=tx, vendor_id=1, user_id=5, booking_id=None, user_name="Walk-in customer", amount=amount, original_amount=amount,
                  meals_amount=amount, total_with_tax=amount, mode_of_payment="cash", payment_use_case="cash", booking_type=kind,
                  settlement_status="completed", source_channel="dashboard")
    back.run("INSERT INTO desk_meal_sales VALUES(1,1,900,CAST(:i AS jsonb),'k')", i='[{"name": "7up", "quantity": 1}]')
    back.run("INSERT INTO meal_returns(meal_sale_id,refund_transaction_id) VALUES(1,901)")
    bid = back.over(10, use="cash")
    back.run("INSERT INTO meal_returns(booking_id,refund_transaction_id) VALUES(:b,:t)", b=bid, t=back.ids(bid)[0])
    back.db.session.commit()
    tables = ("transactions", "desk_meal_sales", "meal_returns")
    before = _snapshot(back, *tables)
    assert back.remove([900, 901], 0).status_code == 200 and back.remove(back.ids(bid), 100).status_code == 200
    # A column added after the discard does not get in the way.
    back.run("ALTER TABLE desk_meal_sales ADD COLUMN later int NOT NULL DEFAULT 4"); back.db.session.commit()
    assert back.back().status_code == 200
    # Entered again in the meantime: refused, nothing half done.
    back.run("INSERT INTO desk_meal_sales VALUES(2,1,:t,'[]','k')", t=back.ids(bid)[0]); back.db.session.commit()
    assert back.back().status_code == 409 and back.one("SELECT count(*) FROM transactions WHERE id IN (900,901)") == 0
    back.run("DELETE FROM desk_meal_sales WHERE id=2"); back.db.session.commit()
    assert back.back().status_code == 200
    back.run("ALTER TABLE desk_meal_sales DROP COLUMN later"); back.db.session.commit()
    assert _snapshot(back, *tables) == before
