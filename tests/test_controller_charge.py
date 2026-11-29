"""Extra controller charging: per session (default) or per hour in 30-minute blocks, tiers kept."""
import importlib.util
import os
import sys
import types
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


cc = load("tested_controller_charge", "services/controller_charge.py")
pm = load("tested_pricing_math", "services/pricing_math.py")


def test_per_session_is_the_default_and_ignores_length():
    total = pm.controller_total(80, [], 2)                        # 2 x 80
    assert cc.apply_mode(total, None, 120) == Decimal("160.00")
    assert cc.apply_mode(total, "per_session", 30) == Decimal("160.00")
    assert cc.apply_mode(total, "weird", 300) == Decimal("160.00")


def test_per_hour_in_30_minute_blocks():
    total = pm.controller_total(80, [], 1)
    assert cc.apply_mode(total, "per_hour", 30) == Decimal("40.00")     # 30 min = half
    assert cc.apply_mode(total, "per_hour", 60) == Decimal("80.00")
    assert cc.apply_mode(total, "per_hour", 90) == Decimal("120.00")
    assert cc.apply_mode(total, "per_hour", 100) == Decimal("160.00")   # 1h40 bills as 2h
    assert cc.apply_mode(pm.controller_total(80, [], 2), "per_hour", 120) == Decimal("320.00")
    assert cc.apply_mode(total, "per_hour", None) == Decimal("80.00")   # unknown length: one hour


def test_tiers_apply_to_the_per_hour_price():
    tiers = [{"quantity": 2, "total_price": 140}]
    assert cc.apply_mode(pm.controller_total(80, tiers, 2), "per_hour", 120) == Decimal("280.00")
    assert cc.apply_mode(pm.controller_total(80, tiers, 3), "per_hour", 60) == Decimal("220.00")


@pytest.fixture
def pg():
    uri = os.getenv("DESK_TEST_URI")
    if not uri:
        pytest.skip("DESK_TEST_URI is required")
    from sqlalchemy import create_engine, text
    schema = "cc_" + uuid.uuid4().hex
    engine = create_engine(uri, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as c:
        c.execute(text(f"CREATE SCHEMA {schema}"))
        c.execute(text("CREATE TABLE controller_pricing_rules(id serial primary key, vendor_id int, available_game_id int, base_price numeric, is_active boolean)"))
        c.execute(text("INSERT INTO controller_pricing_rules(vendor_id,available_game_id,base_price,is_active) VALUES (1,8,80,true)"))
    yield engine, text, schema
    with engine.begin() as c:
        c.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


def test_mode_is_per_session_before_and_after_the_migration_until_set(pg):
    engine, text, schema = pg
    with engine.connect() as c:
        cc._column.clear()
        assert cc.charge_mode(c, 1, 8) == "per_session"           # column not there yet
        c.execute(text((ROOT.parent / "hfg-dashboard/sql/20261129_controller_charge_mode.sql").read_text()
                       if (ROOT.parent / "hfg-dashboard/sql/20261129_controller_charge_mode.sql").exists()
                       else "ALTER TABLE controller_pricing_rules ADD COLUMN IF NOT EXISTS charge_mode varchar(16) DEFAULT 'per_session'"))
        cc._column.clear()
        assert cc.charge_mode(c, 1, 8) == "per_session"
        c.execute(text("UPDATE controller_pricing_rules SET charge_mode='per_hour'"))
        assert cc.charge_mode(c, 1, 8) == "per_hour"
        assert cc.charge_mode(c, 1, 9) == "per_session"            # no rule for that console
