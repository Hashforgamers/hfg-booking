from flask import Flask, make_response, g, request
from flask_cors import CORS
from flask_socketio import SocketIO
from db.extensions import db, migrate, mail
from controllers.booking_controller import booking_blueprint
from controllers.slot_controller import slot_blueprint
from controllers.game_controller import game_blueprint
from controllers.pass_controller import pass_blueprint
from .config import Config
from events.socketio_events import register_socketio_events
from redis import Redis
from rq import Queue
from rq_scheduler import Scheduler

import logging
import os
import time
import uuid
from werkzeug.middleware.proxy_fix import ProxyFix

# Allow all origins for SocketIO
socketio = SocketIO(
    async_mode="gevent",
    cors_allowed_origins="*",
    ping_interval=int(os.getenv("SOCKETIO_PING_INTERVAL_SEC", "25") or 25),
    ping_timeout=int(os.getenv("SOCKETIO_PING_TIMEOUT_SEC", "60") or 60),
    max_http_buffer_size=int(os.getenv("SOCKETIO_MAX_HTTP_BUFFER_BYTES", str(1_000_000)) or 1_000_000),
    logger=os.getenv("SOCKETIO_LOGGER", "false").lower() == "true",
    engineio_logger=os.getenv("ENGINEIO_LOGGER", "false").lower() == "true"
)

def _is_insecure_secret(value: str, placeholders: set[str]) -> bool:
    if not value:
        return True
    candidate = str(value).strip()
    if candidate in placeholders:
        return True
    return len(candidate) < 32


def _validate_production_config(app: Flask) -> None:
    app_env = str(app.config.get("APP_ENV", "development")).lower()
    is_production = app_env in {"prod", "production"}
    if not is_production:
        return
    weak_secret = _is_insecure_secret(
        app.config.get("SECRET_KEY", ""),
        {"dev-secret-change-me", "changeme"},
    )
    weak_jwt_secret = _is_insecure_secret(
        app.config.get("JWT_SECRET_KEY", ""),
        {"dev-jwt-secret-change-me", "dev", "changeme"},
    )
    if weak_secret or weak_jwt_secret:
        raise RuntimeError(
            "In production, SECRET_KEY and JWT_SECRET_KEY must be strong non-default values with length >= 32."
        )


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    _validate_production_config(app)
    if app.config.get("TRUST_PROXY", True):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
    app.json.sort_keys = False
    app.json.compact = True

    db.init_app(app)
    migrate.init_app(app, db)
    mail.init_app(app)

    # Allow all origins for API routes
    CORS(
        app,
        resources={r"/*": {
            "origins": app.config.get("CORS_ALLOWED_ORIGINS", "*"),
            "allow_headers": "*",
            "methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            "expose_headers": ["Content-Type", "Authorization"],
            "supports_credentials": False
        }}
    )

    from models.passPurchase import PassPurchase
    from controllers.whatsapp_controller import register_whatsapp
    register_whatsapp(app)
    from controllers.whatsapp_operations import operations
    app.register_blueprint(operations, url_prefix="/api")
    from controllers.whatsapp_preferences import whatsapp_preferences
    app.register_blueprint(whatsapp_preferences, url_prefix="/api")
    from controllers.whatsapp_payments import whatsapp_payments
    app.register_blueprint(whatsapp_payments, url_prefix="/api")
    from controllers.whatsapp_campaigns import whatsapp_campaigns
    app.register_blueprint(whatsapp_campaigns, url_prefix="/api")
    from controllers.desk_upi_qr import desk_upi_qr
    app.register_blueprint(desk_upi_qr, url_prefix="/api")
    from controllers.desk_operations import desk
    from controllers.desk_meal_sale import desk_meal_sale
    app.register_blueprint(desk_meal_sale, url_prefix="/api")
    from controllers.app_offers import app_offers
    app.register_blueprint(app_offers, url_prefix="/api")
    from controllers.memberships import memberships
    app.register_blueprint(memberships, url_prefix="/api")
    from controllers.cafe_gamers import cafe_gamers
    app.register_blueprint(cafe_gamers, url_prefix="/api")
    from controllers.meal_returns import meal_returns
    app.register_blueprint(meal_returns, url_prefix="/api")
    from controllers.staff_family import staff_family
    app.register_blueprint(staff_family, url_prefix="/api")
    from controllers.desk_payments import desk_payments
    app.register_blueprint(desk_payments, url_prefix="/api")
    app.register_blueprint(desk, url_prefix="/api")
    app.register_blueprint(booking_blueprint, url_prefix="/api")
    app.register_blueprint(slot_blueprint, url_prefix="/api")
    app.register_blueprint(game_blueprint, url_prefix="/api")
    app.register_blueprint(pass_blueprint, url_prefix='/api')
    from controllers.cafe_checkout_controller import cafe_checkout_blueprint
    app.register_blueprint(cafe_checkout_blueprint, url_prefix='/api')
    from controllers.flex_booking_controller import flex_blueprint
    app.register_blueprint(flex_blueprint, url_prefix='/api')
    from controllers.early_release_controller import early_release_blueprint
    app.register_blueprint(early_release_blueprint, url_prefix='/api')
    from controllers.extra_time_controller import extra_time_blueprint
    app.register_blueprint(extra_time_blueprint, url_prefix='/api')
    from controllers.online_consoles_controller import online_consoles_blueprint
    app.register_blueprint(online_consoles_blueprint, url_prefix='/api')
    from controllers.booking_details_controller import booking_details_blueprint
    app.register_blueprint(booking_details_blueprint, url_prefix='/api')
    from controllers.session_players_controller import session_players_blueprint
    app.register_blueprint(session_players_blueprint, url_prefix='/api')
    from controllers.booking_extend_controller import booking_extend_blueprint
    app.register_blueprint(booking_extend_blueprint, url_prefix='/api')
    from controllers.booking_move_controller import booking_move_blueprint
    app.register_blueprint(booking_move_blueprint, url_prefix='/api')
    from controllers.admin_bookings_controller import admin_bookings
    app.register_blueprint(admin_bookings, url_prefix='/api')
    from controllers.desk_rate_quote_controller import desk_rate_quote
    app.register_blueprint(desk_rate_quote, url_prefix='/api')
    from services.cafe_payment_policy import enforce_cafe_payment_policy
    app.before_request(enforce_cafe_payment_policy)

    # Public demo (demo.hashforgamers.com): demo tokens are read-only, and the
    # demo cafes are hidden from the Hash app's slot, game and booking endpoints.
    from utils.demo_mode import install_demo_guard, install_public_hide
    install_public_hide(app, (
        r"^/api/getSlots/vendor/\d+", r"^/api/getSlotsBatch/vendor/\d+", r"^/api/games/vendor/\d+",
        r"^/api/vendor/\d+/passes/available$", r"^/api/bookings/pricing-estimate$",
        r"^/api/bookings$", r"^/api/bookings/confirm$", r"^/api/create_order$", r"^/api/redeem-voucher$",
    ))
    install_demo_guard(app)
    from services.staff_activity import install_staff_activity
    install_staff_activity(app)
    from utils.vendor_route_guard import ALWAYS, install_vendor_route_guard
    install_vendor_route_guard(app, (
        (("PUT",), r"^/api/pay-at-cafe/settings/(?P<vendor>\d+)$"),
        (("GET",), r"^/api/pay-at-cafe/queue-(list|summary)/(?P<vendor>\d+)$"),
        (("GET",), r"^/api/getAllBooking/vendor/(?P<vendor>\d+)/"),
        # Every customer's name, email and phone, and the cafe's earnings.
        (("GET",), r"^/api/vendor/(?P<vendor>\d+)/(bookings|booking-stats)$", ALWAYS),
        (("GET", "PUT"), r"^/api/vendor/(?P<vendor>\d+)/tax-profile$", ALWAYS),
        (("GET",), r"^/api/vendor/(?P<vendor>\d+)/time-wallet/\d+$", ALWAYS),
        (("GET", "POST"), r"^/api/vendor/(?P<vendor>\d+)/users$"),
        (("GET",), r"^/api/vendor/(?P<vendor>\d+)/slot-bookings$"),
        (("GET",), r"^/api/pay-at-cafe/pending/(?P<vendor>\d+)$"),
        (("PUT",), r"^/api/vendor/(?P<vendor>\d+)/booking-field-confi?g$"),
        (("POST", "DELETE"), r"^/api/console-types/vendor/(?P<vendor>\d+)/overrides"),
    ))

    def _is_public_cacheable_path(path: str) -> bool:
        return (
            path.startswith("/api/getSlots/vendor/")
            or path.startswith("/api/games/vendor/")
            or path.startswith("/api/vendor/") and path.endswith("/passes/available")
            or path.startswith("/api/bookings/pricing-estimate")
        )

    @app.before_request
    def _start_request_timer():
        g.request_start_ts = time.perf_counter()
        incoming_request_id = (
            request.headers.get("X-Request-Id")
            or request.headers.get("X-Correlation-Id")
        )
        g.request_id = incoming_request_id or str(uuid.uuid4())

    @app.after_request
    def force_cors_headers(response):
        # Safety net: keep CORS headers present even on error paths/timeouts from Flask handlers.
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Client-Source, X-Requested-With"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Expose-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Max-Age"] = "86400"
        response.headers["X-Request-Id"] = getattr(g, "request_id", "")

        if app.config.get("API_ENABLE_TIMING_HEADERS", True):
            start_ts = getattr(g, "request_start_ts", None)
            if start_ts is not None:
                elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
                response.headers["X-Response-Time-Ms"] = f"{elapsed_ms:.2f}"
                slow_ms = int(app.config.get("API_SLOW_REQUEST_MS", 120) or 120)
                if elapsed_ms >= slow_ms:
                    app.logger.warning(
                        "slow_request request_id=%s method=%s path=%s status=%s elapsed_ms=%.2f",
                        getattr(g, "request_id", "-"),
                        request.method,
                        request.path,
                        response.status_code,
                        elapsed_ms,
                    )

        if "Cache-Control" not in response.headers and request.method == "GET" and response.status_code == 200:
            has_auth_header = bool(request.headers.get("Authorization"))
            if not has_auth_header and _is_public_cacheable_path(request.path):
                response.headers["Cache-Control"] = app.config.get(
                    "API_PUBLIC_CACHE_CONTROL",
                    "public, max-age=15, stale-while-revalidate=30",
                )
            else:
                response.headers["Cache-Control"] = app.config.get("API_PRIVATE_CACHE_CONTROL", "no-store")
        return response

    # Global preflight fallback so browser OPTIONS never hard-fails with 404.
    @app.route("/api", methods=["OPTIONS"])
    @app.route("/api/<path:_path>", methods=["OPTIONS"])
    def api_preflight(_path=None):
        response = make_response("", 204)
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Client-Source, X-Requested-With"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Max-Age"] = "86400"
        return response

    debug_mode = os.getenv("DEBUG_MODE", "false").lower() == "true"
    log_level = logging.DEBUG if debug_mode else logging.WARNING
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    redis_conn = Redis.from_url(app.config["REDIS_URL"])
    queue = Queue("booking_tasks", connection=redis_conn)
    scheduler = Scheduler(queue=queue, connection=redis_conn)
    app.extensions["scheduler"] = scheduler

    socketio.init_app(
        app,
        message_queue=app.config["REDIS_URL"],
        cors_allowed_origins=app.config.get("CORS_ALLOWED_ORIGINS", "*"),
    )
    register_socketio_events(socketio)

    from utils.observability import install_observability
    install_observability(app, "hfg-booking", db)

    return app


app = create_app()
