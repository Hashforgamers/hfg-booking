"""Front Desk > Find booking: by booking ID, name or phone, for one cafe (DESK_TEST_URI)."""
import time
from datetime import timedelta

import jwt
import pytest

from test_admin_bookings_db import KEY, env  # noqa: F401  (fixture)


@pytest.fixture
def find(env):
    env.client.application.config["JWT_SECRET_KEY"] = KEY
    now = int(time.time())
    token = jwt.encode({"iat": now, "exp": now + 600, "sub": {"id": 1, "type": "vendor"}}, KEY, algorithm="HS256")

    def go(q, vendor=1, headers=None):
        env.db.session.rollback()
        return env.client.get(f"/api/vendor/{vendor}/bookings/find", query_string={"q": q},
                              headers={"Authorization": f"Bearer {token}"} if headers is None else headers)
    go.ids = lambda q: [b["booking_id"] for b in go(q).json["bookings"]]
    return go


def _gamer(env, uid, name, phone):
    env.fill("users", id=uid, fid=f"f{uid}", name=name, game_username=f"g{uid}", parent_type="user", platform="app")
    env.fill("contact_info", id=uid, parent_id=uid, parent_type="user", phone=phone, email=f"g{uid}@example.test")


def _give(env, bid, uid, name, shown=None):
    env.run("UPDATE bookings SET user_id=:u WHERE id=:b", u=uid, b=bid)
    env.run("UPDATE transactions SET user_id=:u,user_name=:n WHERE booking_id=:b", u=uid, n=name, b=bid)
    env.run("UPDATE vendor_1_dashboard SET user_id=:u,username=:n WHERE book_id=:b", u=uid, n=shown or name, b=bid)
    env.db.session.commit()


def test_only_this_cafes_signed_in_desk_can_search(env, find):
    mine, theirs = env.book(10), env.book(10, vendor=2)
    assert find("asha", headers={}).status_code == 401
    assert find("asha", vendor=2).status_code == 403
    assert find.ids("Asha") == [mine]
    assert find.ids(str(theirs)) == []


def test_finds_by_id_however_it_is_written(env, find):
    first, second = env.book(10, console=11), env.book(11)
    for typed in (str(first), f"#{first}", f"#BK-{first}", f"bk {first}", f"  {first} "):
        assert find.ids(typed) == [first], typed
    row = find(str(first)).json["bookings"][0]
    assert (row["customer"], row["view"], row["stations"], row["start_time"], row["game_id"], row["payment"]["status"]) == (
        {"name": "Asha", "phone": "9876543210"}, "upcoming", ["PS01"], "10:00", 10, "paid")
    assert find.ids("99999999999999999999") == [] and find.ids(str(second + 500)) == []


def test_finds_by_phone_in_any_format(env, find):
    mine, other = env.book(10), env.book(11)
    _gamer(env, 6, "Kabir", "+91 98200-11223")
    _give(env, other, 6, "Kabir")
    for typed in ("9820011223", "98200 11223", "+91 98200 11223", "09820011223", "1223"):
        assert find.ids(typed) == [other], typed
    assert find.ids("9876543210") == [mine]


def test_made_up_phones_never_match_or_show(env, find):
    walkin = env.book(10)
    _gamer(env, 6, "Kid", "nophone-12345678")
    _give(env, walkin, 6, "Kid")
    assert find.ids("12345678") == []
    assert find("kid").json["bookings"][0]["customer"] == {"name": "Kid", "phone": None}


def test_finds_the_name_typed_at_the_desk_and_friends(env, find):
    booking = env.book(10)
    _give(env, booking, 5, "Asha Rao", shown="Chintu")
    env.fill("booking_squad_members", booking_id=booking, member_position=2, is_captain=False, name_snapshot="Zoya Khan", phone_snapshot="9000011111")
    env.db.session.commit()
    for typed in ("chin", "RAO", "zoya", "90000 11111"):
        assert find.ids(typed) == [booking], typed
    row = find("zoya").json["bookings"][0]
    assert row["customer"]["name"] == "Chintu" and row["friends"] == [{"name": "Zoya Khan", "phone": "9000011111"}]


def test_playing_now_then_next_to_arrive_then_latest(env, find):
    yesterday = env.tomorrow - timedelta(days=2)
    later = env.book(15)
    old = env.book(8, day=yesterday, status="completed", desk="completed")
    recent = env.book(9, day=yesterday, status="completed", desk="completed")
    gone = env.book(12, status="cancelled", desk="cancelled")
    soon = env.book(10)
    live = env.book(9, day=yesterday, status="checked_in", desk="current", console=12)
    assert find.ids("asha") == [live, soon, later, recent, old, gone]


def test_wildcards_and_short_text_match_nothing(env, find):
    env.book(10)
    for typed in ("", " ", "a", "%", "%%", "__", "_s%", "'; --"):
        assert find(typed).status_code == 200 and find.ids(typed) == [], typed


def test_long_lists_are_cut_and_say_so(env, find):
    for hour in range(24):
        env.book(hour)
    for hour in range(8):
        env.book(hour, day=env.tomorrow + timedelta(days=1))
    body = find("asha").json
    assert len(body["bookings"]) == 30 and body["more"] is True


def test_cafe_without_a_dashboard_table(env, find):
    booking = env.book(10)
    env.run("DROP TABLE vendor_1_dashboard"); env.db.session.commit()
    assert find.ids("asha") == [booking]
