"""Booking and player lists load people in bulk (DESK_TEST_URI)."""
from sqlalchemy import event

from test_admin_bookings_db import env  # noqa: F401  (fixture)


def _count(env, path):
    env.db.session.rollback()
    statements = []
    listen = lambda conn, cursor, statement, *rest: statements.append(statement)
    event.listen(env.db.engine, "before_cursor_execute", listen)
    try:
        response = env.client.get(path)
    finally:
        event.remove(env.db.engine, "before_cursor_execute", listen)
    assert response.status_code == 200, response.json
    return response.json, len(statements)


def _player(env, uid):
    env.fill("users", id=uid, fid=f"f{uid}", name=f"Player {uid}", game_username=f"p{uid}", parent_type="user", platform="app")
    env.fill("contact_info", id=uid * 10 + 1, parent_id=uid, parent_type="user", phone=f"90000000{uid}", email=f"p{uid}@example.test")
    env.fill("contact_info", id=uid * 10 + 2, parent_id=uid, parent_type="user", phone="0", email="newer@example.test")


def test_slot_bookings_keep_their_answer_with_a_fixed_number_of_queries(env):
    env.run("ALTER TABLE bookings ALTER COLUMN squad_details TYPE jsonb")  # as in production: DISTINCT needs it
    first = env.book(10)
    path = f"/api/vendor/1/slot-bookings?slot_ids=110,111,112,113&date={env.tomorrow.isoformat()}"
    rows, queries = _count(env, path)
    booking = rows["bookings"][0]
    assert (booking["booking_id"], booking["customer_name"], booking["customer_email"], booking["customer_phone"]) == (
        first, "Asha Rao", "asha@example.test", "9876543210")

    for uid, hour in ((21, 11), (22, 12), (23, 13)):
        _player(env, uid)
        env.run("UPDATE bookings SET user_id=:u WHERE id=:b", u=uid, b=env.book(hour))
    unknown = env.book(13)
    env.run("UPDATE bookings SET user_id=999 WHERE id=:b", b=unknown)
    env.db.session.commit()
    rows, more_queries = _count(env, path)
    seen = {b["user_id"]: (b["customer_name"], b["customer_email"]) for b in rows["bookings"]}
    assert seen == {5: ("Asha Rao", "asha@example.test"), 21: ("Player 21", "p21@example.test"), 22: ("Player 22", "p22@example.test"),
                    23: ("Player 23", "p23@example.test"), 999: ("Unknown", "N/A")}
    assert more_queries == queries


def test_player_list_loads_contacts_in_one_query(env):
    env.book(10)
    _, queries = _count(env, "/api/vendor/1/users")
    for uid, hour in ((21, 11), (22, 12)):
        _player(env, uid)
        env.run("UPDATE transactions SET user_id=:u WHERE booking_id=:b", u=uid, b=env.book(hour))
    env.db.session.commit()
    rows, more_queries = _count(env, "/api/vendor/1/users")
    assert [(r["id"], r["name"]) for r in rows][:2] == [(22, "Player 22"), (21, "Player 21")]
    assert more_queries <= queries
