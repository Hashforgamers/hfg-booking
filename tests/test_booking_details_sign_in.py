"""GET /api/booking/<id>/details names a customer, so it answers only the cafe that has the booking."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, jsonify, request

SOURCE = Path(__file__).resolve().parents[1] / "controllers/booking_controller.py"


@pytest.mark.parametrize("cafe,booking_cafe,status", [(None, 7, 401), (None, None, 401), (8, 7, 404), (7, None, 404)])
def test_other_callers_learn_nothing(cafe, booking_cafe, status):
    tree = ast.parse(SOURCE.read_text())
    view = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "get_booking_details")
    view.decorator_list = []
    booking = booking_cafe and SimpleNamespace(game=SimpleNamespace(vendor_id=booking_cafe))

    class Anything:
        def __getattr__(self, _):
            return self

        def __call__(self, *_, **__):
            return self

        __eq__ = __call__

        def first(self):
            return booking

    app = Flask(__name__)
    space = dict(request=request, jsonify=jsonify, current_app=app, token_vendor_id=lambda: cafe,
                 Booking=Anything(), BookingExtraService=Anything(), joinedload=Anything())
    exec(compile(ast.Module([view], []), str(SOURCE), "exec"), space)
    with app.test_request_context():
        body, code = space["get_booking_details"](1)
    assert code == status
    assert set(body.get_json()) == {"success", "message"}
