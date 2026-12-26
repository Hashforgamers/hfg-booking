"""API for app offers (services.app_offers): managed in the dashboard, shown on the website."""
from flask import Blueprint, jsonify, request

from db.extensions import db
from services import app_offers as offers
from services.vendor_access import require_vendor_permission

app_offers = Blueprint("app_offers", __name__)


@app_offers.before_request
def table_required():
    if request.method != "OPTIONS" and not offers._ready():
        return jsonify(error="App offers are not set up yet. Apply sql/20261226_app_booking_offers.sql."), 503


@app_offers.errorhandler(offers.AppOfferError)
def invalid(error):
    db.session.rollback()
    return jsonify(error=str(error)), 400


@app_offers.get("/vendor/<int:vendor_id>/app-offers")
@require_vendor_permission("pricing.manage")
def list_app_offers(vendor_id):
    return jsonify(offers=offers.current(vendor_id), devices=offers.device_prices(vendor_id))


@app_offers.get("/vendor/<int:vendor_id>/app-offers/live")
def live_app_offer(vendor_id):
    """Public: the offer running now and what each device costs with it. Saved offers never overlap."""
    offer = next((o for o in offers.current(vendor_id) if o["status"] == "running"), None)
    if offer is None:
        return jsonify(offer=None)
    prices = [{"game_id": d["game_id"], "price": d["price"], "offer_price": float(offers.discounted(d["price"], offer["percent_off"]))}
              for d in offers.device_prices(vendor_id)]
    return jsonify(offer={**{key: offer[key] for key in ("name", "percent_off", "ends_at")}, "prices": prices})


@app_offers.post("/vendor/<int:vendor_id>/app-offers")
@require_vendor_permission("pricing.manage")
def create_app_offer(vendor_id):
    offer = offers.create(vendor_id, request.get_json(silent=True))
    db.session.commit()
    return jsonify(offer=offer), 201


@app_offers.delete("/vendor/<int:vendor_id>/app-offers/<int:offer_id>")
@require_vendor_permission("pricing.manage")
def end_app_offer(vendor_id, offer_id):
    ended = offers.end(vendor_id, offer_id)
    db.session.commit()
    return (jsonify(success=True), 200) if ended else (jsonify(error="This offer has already ended."), 404)
