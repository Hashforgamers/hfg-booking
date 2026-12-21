"""A walk-in starts when it is confirmed, not when the desk form was opened."""
from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import text

from test_flex_booking_db import D, D2, enable, env  # noqa: F401  (env is a fixture)


def at(hour, minute, day=D):
    return datetime.combine(day, time(hour, minute))


def body(opened, **extra):
    return dict(gameId=1, startAt=opened.isoformat() + "+05:30", durationMinutes=60, **extra)


def test_start_now_uses_the_server_clock(env):
    enable(env)
    # Form opened at 20:21, confirmed at 20:34: the gamer paid for an hour and gets one.
    _, _, start, minutes = env.controller.parse_request(1, body(at(20, 21), startNow=True), now=at(20, 34))
    assert (start, minutes) == (at(20, 34), 60)


def test_chosen_times_and_extensions_keep_their_start(env):
    enable(env)
    parse = lambda **extra: env.controller.parse_request(1, body(at(20, 21), **extra), now=at(20, 34))[2]
    assert parse() == at(20, 21)
    assert parse(startNow="yes") == at(20, 21)
    assert parse(startNow=True, extendsBookingId=5) == at(20, 21)


@pytest.mark.parametrize("opened,confirmed,day", [(at(23, 40), at(23, 40), D), (at(23, 55), at(0, 5, D2), D2)])
def test_two_hours_over_midnight(env, opened, confirmed, day):
    enable(env)
    request = dict(body(opened, startNow=True), durationMinutes=120)
    quote = env.controller.build_quote(1, request, now=confirmed)
    assert quote["window"]["start_at"] == confirmed.isoformat() + "+05:30"
    assert quote["window"]["end_at"] == (confirmed + timedelta(hours=2)).isoformat() + "+05:30"
    assert quote["booked_date"] == day.isoformat() and quote["live"] and quote["available"]
    assert quote["blocked_slots"][-1]["date"] == D2.isoformat()


def test_seconds_already_gone_are_not_taken_from_the_gamer(env):
    enable(env)
    now = at(20, 34) + timedelta(seconds=28)
    quote = env.controller.build_quote(1, body(at(20, 21), startNow=True), now=now)
    assert quote["window"]["start_at"] == at(20, 35).isoformat() + "+05:30"
    assert quote["window"]["end_at"] == at(21, 35).isoformat() + "+05:30"
    assert quote["live"] and quote["available"]


def test_a_booking_right_after_keeps_the_current_minute(env):
    enable(env)
    now = at(20, 34) + timedelta(seconds=28)
    for book, console in ((901, 11), (902, 12)):
        env.db.session.execute(text("""INSERT INTO vendor_1_dashboard VALUES
            (:b, 9, 1, :c, 'upcoming', :d, '21:34', '22:34')"""), {"b": book, "c": console, "d": D})
    env.db.session.commit()
    quote = env.controller.build_quote(1, body(at(20, 21), startNow=True), now=now)
    assert quote["window"]["start_at"] == at(20, 34).isoformat() + "+05:30" and quote["available"]
