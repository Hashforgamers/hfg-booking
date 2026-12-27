"""Combining repeated gamers, on the real app and a disposable PostgreSQL schema (DESK_TEST_URI)."""
import pytest

from test_admin_bookings_db import env  # noqa: F401  (fixture)
from test_desk_payments_db import desk  # noqa: F401  (fixture)

URL = "/api/vendor/1/gamers/combine"
A, B, C = 7500, 7639, 7641


@pytest.fixture
def cafe(desk):  # noqa: F811
    desk.run("""CREATE TABLE IF NOT EXISTS cafe_activity_audit(id serial, vendor_id int, actor_id varchar(80), actor_name varchar(120),
        action varchar(64), details json, created_at timestamp)""")
    desk.bills = {}
    for n, user in enumerate((A, B, C)):
        desk.fill("users", id=user, fid=f"f{user}", name="Bhanu", game_username=f"bhanu{user}", parent_type="user", platform="dashboard")
        desk.fill("contact_info", id=user, parent_id=user, parent_type="user", phone=None, email=None)
        bid = desk.bills[user] = desk.book(10 + n, paid=60, use="cash")
        desk.run("UPDATE bookings SET user_id=:u WHERE id=:b", u=user, b=bid)
        desk.run("UPDATE transactions SET user_id=:u WHERE booking_id=:b", u=user, b=bid)
        desk.run("UPDATE vendor_1_dashboard SET user_id=:u, book_status='completed' WHERE book_id=:b", u=user, b=bid)
    desk.db.session.commit()
    desk.join = lambda keep, others, who=None, vendor=1: desk.client.post(
        URL.replace("/1/", f"/{vendor}/"), json={"keep_id": keep, "combine_ids": others}, headers=who or desk.headers(vendor))
    desk.back = lambda i: desk.client.post(f"{URL}/{i}/undo", json={}, headers=desk.headers())

    def owners():
        out = [[r[0] for r in desk.run(f"SELECT user_id FROM {table} WHERE {key} = ANY(:b) ORDER BY {key}", b=sorted(desk.bills.values()))]
               for table, key in (("bookings", "id"), ("transactions", "booking_id"), ("vendor_1_dashboard", "book_id"))]
        desk.db.session.rollback()
        return out
    desk.owners = owners
    return desk


def test_everything_moves_to_the_kept_gamer_and_undo_gives_it_back(cafe):
    money = cafe.one("SELECT sum(amount) FROM transactions")
    done = cafe.join(A, [B, C])
    assert done.status_code == 200, done.json
    assert (done.json["combined"], done.json["bookings"], done.json["gamer"]) == (2, 2, {"id": A, "name": "Bhanu"})
    assert cafe.owners() == [[A, A, A]] * 3
    assert cafe.one("SELECT sum(amount) FROM transactions") == money
    assert cafe.one("SELECT count(*) FROM users WHERE name='Bhanu'") == 3  # emptied, never deleted
    found = cafe.client.get("/api/vendor/1/users?q=bhanu&field=name&booked_only=true").json
    assert [g["id"] for g in found] == [A]
    assert cafe.join(A, [B]).status_code == 404  # already empty
    assert cafe.back(done.json["combine_id"]).status_code == 200
    assert cafe.owners() == [[A, B, C]] * 3
    assert cafe.back(done.json["combine_id"]).status_code == 409
    assert cafe.back(99999).status_code == 404


def test_a_record_with_a_phone_can_be_kept_but_not_folded_away(cafe):
    cafe.run("UPDATE contact_info SET phone='9845654785' WHERE parent_id=:u", u=B); cafe.db.session.commit()
    refused = cafe.join(A, [B])
    assert refused.status_code == 409 and "phone" in refused.json["error"]
    assert cafe.owners() == [[A, B, C]] * 3
    assert cafe.join(B, [A, C]).status_code == 200
    assert cafe.owners() == [[B, B, B]] * 3


def test_money_and_live_sessions_stop_the_whole_change(cafe):
    cafe.fill("monthly_credit_accounts", id=9, vendor_id=1, user_id=C, credit_limit=1000, outstanding_amount=60, billing_cycle_day=1, is_active=True)
    cafe.db.session.commit()
    refused = cafe.join(A, [B, C])
    assert refused.status_code == 409 and "credit account" in refused.json["error"]
    assert cafe.owners() == [[A, B, C]] * 3  # B did not move either
    cafe.run("UPDATE vendor_1_dashboard SET book_status='current' WHERE user_id=:u", u=B); cafe.db.session.commit()
    refused = cafe.join(A, [B])
    assert refused.status_code == 409 and "playing now" in refused.json["error"]
    assert cafe.join(C, [A]).status_code == 200  # the one with credit is kept


def test_only_this_cafes_records_and_signed_in_staff(cafe):
    game = cafe.one("SELECT game_id FROM bookings WHERE id=:b", b=cafe.bills[B])
    cafe.run("INSERT INTO available_games SELECT (json_populate_record(g, '{\"id\": 990, \"vendor_id\": 2}')).* FROM available_games g WHERE id=:g", g=game)
    cafe.run("UPDATE bookings SET game_id=990 WHERE id=:b", b=cafe.bills[B])
    cafe.run("UPDATE transactions SET vendor_id=2 WHERE booking_id=:b", b=cafe.bills[B]); cafe.db.session.commit()
    assert cafe.join(A, [B]).status_code == 404  # only plays elsewhere
    assert cafe.join(A, [C]).status_code == 200
    assert cafe.one("SELECT user_id FROM bookings WHERE id=:b", b=cafe.bills[B]) == B
    assert cafe.join(A, [C], who={"X": "1"}).status_code == 401
    assert cafe.join(A, [C], who=cafe.headers(2)).status_code == 403


@pytest.mark.parametrize("keep,others", [(A, []), (A, [A]), (None, [B]), (A, ["x"]), (A, None), (True, [B])])
def test_bad_choices_are_refused(cafe, keep, others):
    assert cafe.join(keep, others).status_code == 400
    assert cafe.owners() == [[A, B, C]] * 3
