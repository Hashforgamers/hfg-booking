"""Cash at the desk needs an open cash-drawer shift; UPI and card do not."""
import os
import uuid

import pytest
from flask import Flask
from sqlalchemy import text

URL = os.getenv('PAYMENT_TEST_DATABASE_URL', '')
pytestmark = pytest.mark.skipif(not URL.startswith('postgresql'), reason='needs PAYMENT_TEST_DATABASE_URL (PostgreSQL)')


@pytest.fixture
def guard():
    from db.extensions import db
    from services import cash_shift_guard
    schema = 'shift_guard_' + uuid.uuid4().hex[:10]
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=URL,
                      SQLALCHEMY_ENGINE_OPTIONS={'connect_args': {'options': f'-csearch_path={schema}'}})
    db.init_app(app)
    with app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA {schema}'))
        yield cash_shift_guard, db, schema
        db.session.rollback()
        db.session.remove()
        with db.engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))


def test_cash_blocked_without_shift_upi_allowed(guard):
    g, db, _ = guard
    db.session.execute(text("CREATE TABLE cafe_staff_shifts (id varchar(36) primary key, vendor_id int, "
                            "opened_at timestamp, closed_at timestamp)"))
    db.session.commit()
    for mode in ('upi', 'card', 'pay_at_cafe', 'pending', 'monthly_credit', 'UPI'):
        assert g.cash_shift_block(7, mode) is None
    for mode in ('cash', 'Cash', 'offline'):
        response, status = g.cash_shift_block(7, mode)
        assert status == 409 and response.json['code'] == 'shift_required'
        with pytest.raises(g.ShiftRequired):
            g.require_cash_shift(7, mode)
    db.session.execute(text("INSERT INTO cafe_staff_shifts VALUES ('s1', 8, now(), NULL), ('s2', 7, now(), now())"))
    assert g.cash_shift_block(7, 'cash') is not None  # closed shift and another cafe's shift do not count
    db.session.execute(text("INSERT INTO cafe_staff_shifts VALUES ('s3', 7, now(), NULL)"))
    assert g.cash_shift_block(7, 'cash') is None
    assert g.open_shift_id(7) == 's3'


def test_missing_table_does_not_block_or_poison_transaction(guard):
    g, db, _ = guard
    db.session.execute(text('CREATE TABLE t (x int)'))
    assert g.cash_shift_block(7, 'cash') is None  # fails open: shift table not deployed yet
    db.session.execute(text('INSERT INTO t VALUES (1)'))  # outer transaction still usable
    assert db.session.execute(text('SELECT count(*) FROM t')).scalar() == 1
