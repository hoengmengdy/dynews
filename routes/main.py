from flask import (Blueprint, Response, abort, current_app, render_template, request, send_from_directory, session,
                   url_for)
from markupsafe import escape

from models import Article, Category, db, utcnow
from services import fetchers, queries
from services.rss_service import fetch_and_store_news

main = Blueprint("main", __name__)
PER_PAGE = 12


def paginate(query, per_page=PER_PAGE):
    page = request.args.get("page", 1, type=int)
    return query.paginate(page=max(page or 1, 1), per_page=per_page, max_per_page=50, error_out=False)


def clean_slug(value):
    value = "".join(c for c in (value or "").lower() if c.isalnum() or c in "-_")[:80]
    if not value:
        abort(404)
    return value


# Kept for backwards compatibility with older imports.
re_category = clean_slug


@main.route("/")
def index():
    lead_items = queries.featured(5)
    if not lead_items and current_app.config["SQLALCHEMY_DATABASE_URI"] == "sqlite://":
        # Ephemeral serverless database: import on the first visit of a fresh instance.
        try:
            fetch_and_store_news(force=True)
            lead_items = queries.featured(5)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Automatic RSS import failed")
    shown = [a.id for a in lead_items]
    latest_items = queries.latest(14, exclude_ids=shown)
    trending = queries.trending(6)
    return render_template(
        "index.html",
        lead=lead_items[0] if lead_items else None,
        secondary=lead_items[1:],
        latest=latest_items,
        trending=trending,
        popular=queries.popular(5),
        sections=queries.home_sections(4, exclude_ids=shown),
    )


@main.route("/latest")
def latest():
    return render_template("category.html", title="Latest News", kicker="Updated continuously",
                           description="Every story, newest first.", category=None,
                           pagination=paginate(queries.published().order_by(*queries.NEWEST)))


@main.route("/category/<category>")
def category(category):
    slug = clean_slug(category)
    record = Category.query.filter_by(slug=slug).first()
    query = queries.published().filter(Article.category == slug)
    if not record and not query.first():
        abort(404)
    name = record.name if record else slug.replace("-", " ").title()
    return render_template("category.html", title=f"{name}", kicker="Section", category=record or {"slug": slug, "name": name},
                           description=record.description if record else None,
                           pagination=paginate(query.order_by(*queries.NEWEST)))


@main.route("/source/<path:name>")
def source(name):
    name = name.strip()[:120]
    query = queries.published().filter(Article.source == name)
    if not query.first():
        abort(404)
    return render_template("category.html", title=name, kicker="Publisher", category=None,
                           description=f"Headlines and summaries from {name}.",
                           pagination=paginate(query.order_by(*queries.NEWEST)))


@main.route("/img/<int:article_id>")
def article_image(article_id):
    """Image for a story whose feed had none.

    The first request reads the og:image of the publisher's article page once,
    stores it, and redirects; later requests (and pages) use the stored image.
    Only the story's stored source URL is ever fetched, so callers can't make the
    server request arbitrary addresses.
    """
    from flask import redirect

    fallback = url_for("static", filename="images/fallback-news.svg")
    item = db.session.get(Article, article_id)
    if not item or not item.is_published:
        abort(404)
    if not item.image_url and not item.image_checked_at and item.has_external_link:
        found = fetchers.safe_url(fetchers.lookup_page_image(item.source_url))
        item.image_url = fetchers.upgrade_image_url(found) if found else None
        item.image_checked_at = utcnow()
        db.session.commit()
    if item.image_url:
        response = redirect(item.image_url, code=302)
        response.headers["Cache-Control"] = "public, max-age=86400"
    else:
        response = redirect(fallback, code=302)
        response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@main.route("/article/<slug>")
def article(slug):
    item = Article.query.filter_by(slug=slug[:550]).first_or_404()
    if not item.is_published and not session.get("admin_authenticated"):
        abort(404)
    return render_template("article.html", article=item, related=queries.related(item, 4),
                           latest=queries.latest(5, exclude_ids=[item.id]))


@main.route("/search")
def search():
    q = request.args.get("q", "").strip()[:200]
    category_slug = request.args.get("category", "").strip()[:80] or None
    source_name = request.args.get("source", "").strip()[:120] or None
    has_query = bool(q or category_slug or source_name)
    query = queries.search(q, category_slug, source_name) if has_query else Article.query.filter(db.false())
    return render_template("search.html", q=q, selected_category=category_slug, selected_source=source_name,
                           has_query=has_query, publishers=queries.publishers(), pagination=paginate(query))


@main.route("/bookmarks")
def bookmarks():
    return render_template("bookmarks.html")


@main.route("/sitemap.xml")
def sitemap():
    def url(loc, lastmod=None, freq=None, priority=None):
        parts = [f"<loc>{escape(loc)}</loc>"]
        if lastmod:
            parts.append(f"<lastmod>{lastmod.strftime('%Y-%m-%dT%H:%M:%SZ')}</lastmod>")
        if freq:
            parts.append(f"<changefreq>{freq}</changefreq>")
        if priority:
            parts.append(f"<priority>{priority}</priority>")
        return "<url>" + "".join(parts) + "</url>"

    urls = [url(url_for("main.index", _external=True), freq="always", priority="1.0"),
            url(url_for("main.latest", _external=True), freq="always", priority="0.9")]
    for (slug,) in db.session.query(Article.category).filter(Article.is_published.is_(True)).distinct():
        urls.append(url(url_for("main.category", category=slug, _external=True), freq="hourly", priority="0.8"))
    rows = (db.session.query(Article.slug, Article.updated_at).filter(Article.is_published.is_(True))
            .order_by(Article.published_at.desc()).limit(5000))
    urls += [url(url_for("main.article", slug=slug, _external=True), lastmod=updated, priority="0.6") for slug, updated in rows]
    xml = ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + "".join(urls) + "</urlset>")
    return Response(xml, mimetype="application/xml")


@main.route("/robots.txt")
def robots():
    body = ("User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /api/\n"
            f"Sitemap: {url_for('main.sitemap', _external=True)}\n")
    return Response(body, mimetype="text/plain")


@main.route("/cover.jpg")
def cover():
    """Default social-share image (1200×630), also used as the fallback og:image."""
    response = send_from_directory(current_app.static_folder, "images/cover.jpg", mimetype="image/jpeg", max_age=86400)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@main.route("/ads.txt")
def ads_txt():
    """Authorized sellers file, generated from ADSENSE_CLIENT so it always matches the ad code."""
    client = current_app.config.get("ADSENSE_CLIENT", "")
    lines = [f"google.com, {client.removeprefix('ca-')}, DIRECT, f08c47fec0942fa0"] if client else []
    return Response("\n".join(lines) + "\n", mimetype="text/plain")
