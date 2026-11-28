import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, render_template, request, session
from flask_wtf.csrf import CSRFError, CSRFProtect

from config import Config
from models import ImportStatus, db

csrf = CSRFProtect()
log = logging.getLogger(__name__)
ASSET_VERSION = "2.3.0"


def ensure_schema():
    """Create missing tables, apply additive migrations and seed defaults."""
    from services.migrations import ensure_schema as run_migrations

    db.create_all()
    run_migrations()


def register_template_helpers(app):
    tz = ZoneInfo(app.config.get("APP_TIMEZONE", "Asia/Phnom_Penh"))

    def to_local(value):
        if not value:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(tz)

    @app.template_filter("relative_time")
    def relative_time(value):
        if not value:
            return "Unknown date"
        delta = datetime.now(timezone.utc).replace(tzinfo=None) - value
        if delta.total_seconds() < 0:
            return "Just now"
        if delta.days >= 7:
            return to_local(value).strftime("%b %d, %Y")
        if delta.days:
            return f"{delta.days} day{'s' if delta.days != 1 else ''} ago"
        hours = delta.seconds // 3600
        if hours:
            return f"{hours} hour{'s' if hours != 1 else ''} ago"
        minutes = delta.seconds // 60
        return "Just now" if minutes < 1 else f"{minutes} minute{'s' if minutes != 1 else ''} ago"

    @app.template_filter("local_time")
    def local_time(value, fmt=None):
        """Format a UTC datetime in the site time zone (Asia/Phnom_Penh)."""
        local = to_local(value)
        if not local:
            return "—"
        return local.strftime(fmt) if fmt else local.strftime("%b %d, %Y · %H:%M") + " GMT+7"

    @app.template_filter("iso_utc")
    def iso_utc(value):
        return value.replace(tzinfo=timezone.utc).isoformat() if value else ""

    @app.template_filter("video")
    def video_filter(url):
        from services.video import parse_video

        return parse_video(url)

    @app.template_filter("paragraphs")
    def paragraphs(value):
        return [p.strip() for p in (value or "").replace("\r\n", "\n").split("\n\n") if p.strip()]

    @app.context_processor
    def inject_globals():
        from services import cache
        from services.queries import breaking, nav_categories

        try:
            categories = nav_categories()
            breaking_news = cache.cached("breaking_ticker", 60, lambda: [
                {"title": a.title, "slug": a.slug, "published_at": a.published_at} for a in breaking(8)])
        except Exception:  # never break page rendering because of navigation data
            log.exception("Could not load navigation data")
            db.session.rollback()
            categories, breaking_news = [], []
        return {
            "site_name": app.config["SITE_NAME"],
            "adsense_client": app.config.get("ADSENSE_CLIENT", ""),
            "ad_global_scripts": app.config.get("AD_GLOBAL_SCRIPTS", False),
            "social_title": app.config.get("SOCIAL_TITLE") or app.config["SITE_NAME"],
            "social_description": app.config.get("SOCIAL_DESCRIPTION") or app.config["SITE_TAGLINE"],
            "site_tagline": app.config["SITE_TAGLINE"],
            "nav_categories": [c for c in categories if c["show_in_nav"] and c["count"]],
            "all_categories": categories,
            "breaking_news": breaking_news,
            "asset_version": ASSET_VERSION,
            "now_local": datetime.now(tz),
            "is_admin": bool(session.get("admin_authenticated")),
        }


def register_error_handlers(app):
    def wants_json():
        return request.path.startswith("/api/")

    def error(code, title, message):
        if wants_json():
            return jsonify({"error": {"code": code, "message": message}}), code
        return render_template("error.html", code=code, title=title, message=message), code

    app.register_error_handler(400, lambda e: error(400, "Bad request", "The request could not be processed."))
    app.register_error_handler(401, lambda e: error(401, "Unauthorized", "Authentication is required."))
    app.register_error_handler(403, lambda e: error(403, "Forbidden", "You do not have access to this page."))
    app.register_error_handler(404, lambda e: error(404, "Page not found", "The story or page you were looking for doesn’t exist or was removed."))
    app.register_error_handler(405, lambda e: error(405, "Method not allowed", "This action is not supported here."))
    app.register_error_handler(429, lambda e: error(429, "Too many requests", "Please wait a moment and try again."))
    app.register_error_handler(CSRFError, lambda e: error(400, "Session expired", "Your form session expired. Please go back, refresh the page and try again."))

    @app.errorhandler(500)
    def server_error(e):
        db.session.rollback()
        return error(500, "Something went wrong", "An unexpected error occurred. Please try again shortly.")


def register_response_policies(app):
    @app.after_request
    def headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.path.startswith(("/admin", "/api/cron")):
            response.headers["Cache-Control"] = "no-store"
        elif (request.method == "GET" and response.status_code == 200 and "Cache-Control" not in response.headers
              and not request.path.startswith("/static") and not session.modified and not session.get("admin_authenticated")
              and "Set-Cookie" not in response.headers):
            ttl = app.config.get("PUBLIC_CACHE_SECONDS", 60)
            response.headers["Cache-Control"] = f"public, max-age={ttl}, s-maxage={ttl * 2}, stale-while-revalidate=300"
        return response


CRAWLER_HINTS = ("bot", "crawl", "spider", "slurp", "facebookexternalhit", "facebookcatalog", "embedly",
                 "whatsapp", "telegram", "discord", "slack", "linkedin", "skype", "vkshare", "pinterest", "preview")


def is_crawler(user_agent):
    agent = (user_agent or "").lower()
    return any(hint in agent for hint in CRAWLER_HINTS)


def register_on_request_sync(app):
    """Serverless fallback: refresh stale news while handling a page request."""
    if not app.config.get("SYNC_ON_REQUEST"):
        return
    import time as _time

    last_check = {"at": float("-inf")}

    @app.before_request
    def refresh_if_stale():
        if request.method != "GET" or request.path.startswith(("/static", "/admin", "/api")):
            return
        if is_crawler(request.headers.get("User-Agent", "")):
            return  # link-preview bots (X, Facebook, Telegram…) time out quickly: never make them wait
        now = _time.monotonic()
        if now - last_check["at"] < 60:
            return  # check at most once a minute per server instance
        last_check["at"] = now
        try:
            from services.scheduler import sync_due
            from services.rss_service import run_sync

            due, _ = sync_due()
            if due:
                run_sync(trigger="request", lookup_images=False, deadline_seconds=8, only_if_due=True)
        except Exception:
            db.session.rollback()
            log.exception("On-request synchronization failed")


def database_kind(uri):
    if uri.startswith("postgresql"):
        return "postgresql"
    if uri in ("sqlite://", "sqlite:///:memory:"):
        return "sqlite-memory"
    return "sqlite" if uri.startswith("sqlite") else uri.split(":", 1)[0]


DB_ERROR_CATEGORIES = [
    ("password authentication failed", "wrong username or password"),
    ("could not translate host name", "database host not found"),
    ("failed to resolve host", "database host not found"),
    ("name or service not known", "database host not found"),
    ("nodename nor servname", "database host not found"),
    ("does not exist", "database or user does not exist"),
    ("timeout", "connection timed out"),
    ("timed out", "connection timed out"),
    ("connection refused", "connection refused"),
    ("ssl", "SSL required or rejected"),
    ("endpoint", "database endpoint disabled or deleted"),
    ("suspended", "database suspended"),
    ("too many connections", "too many connections"),
    ("invalid dsn", "invalid connection string"),
    ("missing \"=\"", "invalid connection string"),
]


def classify_db_error(message):
    """Map a driver error to a short category. The raw message may contain host or user names."""
    lowered = message.lower()
    for needle, category in DB_ERROR_CATEGORIES:
        if needle in lowered:
            return category
    return "connection failed"


def check_database(app):
    """On serverless hosts, fall back to a temporary database if PostgreSQL is unreachable.

    Keeps the site online instead of failing every request; /api/health and the
    admin dashboard report the fallback so it can be fixed.
    """
    app.config["DATABASE_FALLBACK"] = None
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    if not uri.startswith("postgresql") or not app.config.get("DATABASE_FALLBACK_ENABLED", bool(os.getenv("VERCEL"))):
        return
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    try:
        engine = create_engine(uri, poolclass=NullPool, connect_args={"connect_timeout": 6})
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        engine.dispose()
    except Exception as exc:  # never log the URL or driver message: they can contain the password
        reason = type(exc).__name__
        if isinstance(exc, ImportError) and getattr(exc, "name", None):
            reason += f": {exc.name}"  # the missing module name is safe to show
        else:
            reason += f": {classify_db_error(str(exc))}"
        log.error("PostgreSQL is unreachable (%s); using a temporary in-memory database instead.", reason)
        if not isinstance(exc, ImportError):
            # Detail for the private server log only, with any credentials removed.
            from urllib.parse import urlparse

            detail = str(exc)
            parsed = urlparse(uri)
            for secret in filter(None, [uri, parsed.password]):
                detail = detail.replace(secret, "***")
            log.error("PostgreSQL connection detail: %s", detail[:500])
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite://"
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {}
        app.config["DATABASE_FALLBACK"] = reason


def create_app(config_object=Config, start_scheduler=True):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)  # defaults for every setting
    if config_object is not Config:
        app.config.from_object(config_object)
    if not app.config.get("TESTING") and app.config["SECRET_KEY"] == "dev-only-change-me" and (os.getenv("VERCEL") or os.getenv("RENDER")):
        log.warning("SECRET_KEY is using the development default. Set a long random SECRET_KEY in production.")
    check_database(app)
    db.init_app(app)
    csrf.init_app(app)

    from routes.admin import admin
    from routes.api import api
    from routes.main import main

    app.register_blueprint(main)
    app.register_blueprint(api)
    app.register_blueprint(admin)
    csrf.exempt(api)

    register_template_helpers(app)
    register_error_handlers(app)
    register_response_policies(app)
    register_on_request_sync(app)

    with app.app_context():
        ensure_schema()
        if db.session.get(ImportStatus, 1) is None:
            db.session.add(ImportStatus(id=1, last_status="Never run"))
            db.session.commit()

    if start_scheduler and app.config.get("SCHEDULER_ENABLED") and not app.config.get("TESTING"):
        # Started lazily by the first request each worker serves, so importing the
        # module (tests, CLI tools, migrations) never spawns background threads.
        from services.scheduler import init_scheduler

        @app.before_request
        def start_scheduler_once():
            init_scheduler(app)
    return app


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()

if __name__ == "__main__":
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")),
            debug=os.getenv("FLASK_DEBUG", "true").lower() == "true")
