"""Settings > Stations open for booking: fewer stations online, and stations out of service (DESK_TEST_URI)."""
from pathlib import Path

import pytest

from test_admin_bookings_db import env  # noqa: F401  (fixture)
from test_app_checkout_db import PC, PS5, shop  # noqa: F401  (fixture)
from test_app_offers_db import DESK, WEB, cafe  # noqa: F401  (fixture)

SQL = (Path(__file__).resolve().parents[1] / "sql/20261229_online_console_limits.sql").read_text()
SLOT = 510


@pytest.fixture
def online(cafe):
    cafe.run(SQL); cafe.run(SQL); cafe.db.session.commit()
    from controllers import game_controller
    game_controller._GAMES_BY_VENDOR_CACHE.clear()

    def limit(value, game=PC, vendor=1):
        cafe.db.session.rollback()
        return cafe.client.put(f"/api/vendor/1/online-consoles/{game}", json={"online_limit": value}, headers=cafe.owner(vendor))

    def free(headers=None, game=PC, slot=SLOT):
        cafe.db.session.rollback()
        day = cafe.day.strftime("%Y%m%d")
        one = {s["slot_id"]: s for s in cafe.client.get(f"/api/getSlots/vendor/1/game/{game}/{day}", headers=headers).json["slots"]}[slot]
        batch = cafe.client.post("/api/getSlotsBatch/vendor/1", headers=headers, json={"game_ids": [game], "dates": [day]}).json[day]
        assert one["available_slot"] == {s["slot_id"]: s for s in batch}[slot]["available_slot"]
        assert one["is_available"] == (one["available_slot"] > 0)
        return one["available_slot"]

    def menu(headers=None):
        cafe.db.session.rollback()
        return {g["id"]: g["total_slots"] for g in cafe.client.get("/api/games/vendor/1", headers=headers).json["games"]}

    def repair(console, status="Under Maintenance"):
        cafe.run("DELETE FROM maintenance_status WHERE console_id=:c", c=console)
        cafe.run("INSERT INTO maintenance_status(console_id,available_status) VALUES(:c,:s)", c=console, s=status)
        cafe.db.session.commit()

    cafe.limit, cafe.free_units, cafe.menu, cafe.repair = limit, free, menu, repair
    return cafe


def test_everything_is_online_until_the_cafe_chooses(online):
    assert online.free_units() == online.free_units(WEB) == online.free_units(DESK) == 4
    assert online.menu() == {PS5: 2, PC: 4}


def test_a_limit_lowers_the_app_and_website_but_not_the_desk(online):
    assert online.limit(1).json["online_limit"] == 1
    assert online.free_units() == online.free_units(WEB) == 1 and online.free_units(DESK) == 4
    assert online.menu() == online.menu(WEB) == {PS5: 2, PC: 1} and online.menu(DESK) == {PS5: 2, PC: 4}


def test_the_limit_counts_online_bookings_only(online):
    online.limit(2)
    online.run("UPDATE vendor_1_slot SET available_slot=3 WHERE slot_id=510"); online.db.session.commit()
    assert online.free_units() == 2  # a walk-in took one of the other two
    first = online.ids(online.hold([SLOT], game=PC))
    assert online.free_units() == 1
    online.ids(online.hold([SLOT], game=PC, user=6))
    assert online.free_units() == 0 and online.free_units(DESK) >= 1
    refused = online.hold([SLOT], game=PC, user=7)
    assert refused.status_code == 400 and refused.json["message"] == "No slots available for booking"
    online.run("UPDATE bookings SET status='cancelled' WHERE id=:b", b=first[0]); online.db.session.commit()
    online.ids(online.hold([SLOT], game=PC, user=7))


def test_a_squad_cannot_go_over_the_limit(online):
    online.limit(2)
    squad = lambda n: {"squad_details": {"enabled": True, "player_count": n, "members": []}}
    assert online.hold([SLOT], game=PC, **squad(3)).status_code == 400
    online.ids(online.hold([SLOT], game=PC, **squad(2)))
    assert online.free_units() == 0


def test_a_hidden_console_type_leaves_the_app_and_cannot_be_booked(online):
    online.limit(0)
    assert online.menu() == online.menu(WEB) == {PS5: 2} and online.free_units() == 0
    types = online.client.get("/api/games/vendor/1").json["console_types"]
    assert PC not in [t["available_game_id"] for t in types]
    assert online.hold([SLOT], game=PC).status_code == 400
    assert online.free_units(DESK) == 4


def test_a_station_out_of_service_is_gone_everywhere(online):
    online.repair(51)
    assert online.free_units() == online.free_units(DESK) == 3 and online.menu()[PC] == 3
    for user in (5, 6, 7):
        online.ids(online.hold([SLOT], game=PC, user=user))
    assert online.free_units(DESK) == 0
    assert online.bc._precheck_slot_booking_eligibility(1, SLOT, online.day, 1) == "The remaining stations are out of service. Choose another time."
    from services.booking_service import BookingService
    with pytest.raises(ValueError, match="out of service"):  # what the front desk calls
        BookingService.create_booking(SLOT, PC, 5, None, online.day, commit=False)
    online.repair(51, "Available")
    assert online.free_units(DESK) == 1


def test_a_broken_station_a_booking_holds_is_not_taken_off_twice(online):
    online.repair(11)
    online.book(10, console=11)
    assert online.free_units(DESK, game=PS5, slot=110) == 1 and online.free_units(DESK, game=PS5, slot=111) == 1


def test_broken_stations_lower_the_online_number_only_below_the_limit(online):
    online.limit(3); online.repair(51)
    assert online.free_units() == 3 and online.menu()[PC] == 3
    online.repair(52)
    assert online.free_units() == 2 and online.menu()[PC] == 2


def test_the_owner_reads_and_saves(online):
    online.limit(1); online.repair(54)
    data = online.client.get("/api/vendor/1/online-consoles", headers=online.owner()).json
    pc = next(g for g in data["games"] if g["game_id"] == PC)
    assert data["schema_ready"] and pc["online_limit"] == 1 and [s["out_of_service"] for s in pc["stations"]] == [False] * 3 + [True]
    assert online.limit(4).json["online_limit"] is None and online.free_units() == 3
    for bad in (-1, "2", True, 1.5):
        assert online.limit(bad).status_code == 400
    assert online.limit(1, game=20).status_code == 404   # another cafe's console type
    assert online.limit(1, vendor=2).status_code == 403
    assert online.client.get("/api/vendor/1/online-consoles").status_code == 401


def test_booking_works_before_the_migration(cafe):
    owner = cafe.owner()
    assert cafe.client.get("/api/vendor/1/online-consoles", headers=owner).json["schema_ready"] is False
    assert cafe.client.put("/api/vendor/1/online-consoles/50", json={"online_limit": 1}, headers=owner).status_code == 503
    cafe.ids(cafe.hold([SLOT], game=PC))
