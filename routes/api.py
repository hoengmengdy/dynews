"""Public JSON API (read-only) plus the authenticated cron trigger.

Collections share one envelope: ``items, page, pages, per_page, total, has_next``.
Errors use ``{"error": {"code", "message"}}`` (see app.register_error_handlers).
"""
import hmac
import threading
import time

from flask import Blueprint, abort, current_app, jsonify, request

from models import Article, ImportStatus, db
from services import queries

api = Blueprint("api", __name__, url_prefix="/api")

_view_guard = {}
_view_lock = threading.Lock()


def collection(query, default_per_page=20):
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = min(max(request.args.get("per_page", default_per_page, type=int) or default_per_page, 1), 50)
    p = query.paginate(page=page, per_page=per_page, max_per_page=50, error_out=False)
    return jsonify({"items": [a.to_dict() for a in p.items], "page": p.page, "pages": p.pages,
                    "per_page": per_page, "total": p.total, "has_next": p.has_next})


def items_response(items):
    return jsonify({"items": [a.to_dict() for a in items], "total": len(items)})


@api.get("/news")
@api.get("/news/latest")
def news():
    ids = request.args.get("ids", "")
    if ids:
        wanted = [int(i) for i in ids.split(",") if i.strip().isdigit()][:100]
        rows = {a.id: a for a in queries.published().filter(Article.id.in_(wanted or [0])).all()}
        return items_response([rows[i] for i in wanted if i in rows])
    query = queries.search(request.args.get("q", ""), request.args.get("category") or None,
                           request.args.get("source") or None)
    if request.args.get("sort") == "popular":
        query = query.order_by(None).order_by(Article.view_count.desc(), *queries.NEWEST)
    return collection(query)


@api.get("/news/breaking")
def breaking():
    return items_response(queries.breaking(10))


@api.get("/news/trending")
def trending():
    return items_response(queries.trending(10))


@api.get("/news/popular")
def popular():
    return items_response(queries.popular(10))


@api.get("/news/<int:article_id>")
def item(article_id):
    article = db.get_or_404(Article, article_id)
    if not article.is_published:
        abort(404)
    return jsonify(article.to_dict())


@api.post("/news/<int:article_id>/view")
def record_view(article_id):
    """Count a page view. Throttled per client so refreshes don't inflate counts."""
    agent = (request.headers.get("User-Agent") or "").lower()
    if any(bot in agent for bot in ("bot", "crawl", "spider", "preview")):
        return jsonify({"ok": True, "counted": False})
    client = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    key, now = (client, article_id), time.monotonic()
    with _view_lock:
        if len(_view_guard) > 20000:
            _view_guard.clear()
        if now - _view_guard.get(key, -1e9) < 1800:
            return jsonify({"ok": True, "counted": False})
        _view_guard[key] = now
    updated = (db.session.query(Article).filter(Article.id == article_id, Article.is_published.is_(True))
               .update({Article.view_count: Article.view_count + 1, Article.updated_at: Article.updated_at},
                       synchronize_session=False))
    db.session.commit()
    if not updated:
        abort(404)
    return jsonify({"ok": True, "counted": True})


@api.get("/categories")
def categories():
    return jsonify([{"name": c["name"], "slug": c["slug"], "count": c["count"]}
                    for c in queries.nav_categories() if c["count"]])


@api.get("/sources")
def sources():
    return jsonify(queries.publishers())


@api.get("/search")
def search():
    q = request.args.get("q", "").strip()[:200]
    query = queries.search(q, request.args.get("category") or None) if q else Article.query.filter(db.false())
    return collection(query)


@api.get("/status")
def status():
    row = db.session.get(ImportStatus, 1)
    return jsonify({"last_success_at": row.last_success_at.isoformat() + "Z" if row and row.last_success_at else None,
                    "articles": queries.published().count()})


@api.get("/health")
def health():
    """Which database is in use and whether it answers. Never exposes credentials."""
    from app import database_kind

    kind = database_kind(current_app.config["SQLALCHEMY_DATABASE_URI"])
    body = {"ok": True, "database": kind, "persistent": kind in ("postgresql", "sqlite"),
            "fallback": current_app.config.get("DATABASE_FALLBACK")}
    try:
        body["articles"] = Article.query.count()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Health check query failed")
        body["ok"] = False
    response = jsonify(body)
    response.status_code = 200 if body["ok"] else 503
    response.headers["Cache-Control"] = "no-store"
    return response


@api.route("/cron/sync", methods=["GET", "POST"])
def cron_sync():
    """Trigger a sync from Vercel Cron, GitHub Actions or any external scheduler.

    Requires ``Authorization: Bearer <CRON_SECRET>``. Returns 404 when no secret
    is configured so the endpoint is invisible by default.
    """
    secret = current_app.config.get("CRON_SECRET")
    if not secret:
        abort(404)
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not supplied or not hmac.compare_digest(supplied, secret):
        abort(401)
    from services.rss_service import run_sync

    force = request.args.get("force") == "1"
    result = run_sync(trigger="cron", only_if_due=not force)
    keys = ("found", "added", "duplicates", "failed", "skipped", "status", "run_id", "reason")
    return jsonify({k: result.get(k) for k in keys} | {"errors": len(result.get("errors", []))})
