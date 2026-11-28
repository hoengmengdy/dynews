"""Session-protected admin dashboard. Every state-changing route is POST + CSRF."""
import hmac
import re
import threading
import time
import uuid
from datetime import timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from sqlalchemy import func, or_
from werkzeug.security import check_password_hash

from forms import (ActionForm, ArticleForm, CategoryDeleteForm, CategoryForm, LoginForm, SourceForm,
                   SyncSettingsForm)
from models import Article, Category, ImportStatus, NewsSource, SyncLog, SyncRun, db, utcnow
from services import cache
from services.categorizer import GENERAL_CATEGORIES
from services.fetchers import fetch_source
from services.video import parse_video
from services.locks import lock_holder
from services.rss_service import SYNC_LOCK, article_slug, run_sync
from services.migrations import title_fingerprint
from services.scheduler import next_run_estimate, scheduler_running
from services.settings import all_settings, set_setting

admin = Blueprint("admin", __name__, url_prefix="/admin")
PER_PAGE = 25

_failed_logins = {}
_failed_lock = threading.Lock()


# --------------------------------------------------------------------------- helpers

def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("admin_authenticated"):
            return redirect(url_for("admin.login", next=request.full_path if request.method == "GET" else None))
        return view(*args, **kwargs)
    return wrapped


def require_action_form():
    form = ActionForm()
    if not form.validate_on_submit():
        abort(400)
    return form


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target.rstrip("?")
    return url_for("admin.dashboard")


def back(default_endpoint, **values):
    return redirect(safe_next(request.form.get("next")) if request.form.get("next") else url_for(default_endpoint, **values))


def paginate(query):
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    return query.paginate(page=page, per_page=PER_PAGE, max_per_page=100, error_out=False)


def category_choices():
    return [(c.slug, c.name) for c in Category.query.order_by(Category.sort_order, Category.name)]


def local_tz():
    return ZoneInfo(current_app.config.get("APP_TIMEZONE", "Asia/Phnom_Penh"))


def slug_from(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:80] or "category"


def client_ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()


def flash_sync_result(result):
    if result.get("skipped"):
        flash(result.get("reason") or "Synchronization skipped.", "info")
        return
    message = (f"Sync finished: {result['found']} found, {result['added']} new, {result['duplicates']} duplicates, "
               f"{len(result['errors'])} source error(s).")
    flash(message, "success" if not result["errors"] else "warning")


@admin.app_context_processor
def admin_context():
    return {"action_form": ActionForm()} if request.path.startswith("/admin") else {}


# --------------------------------------------------------------------------- auth

@admin.route("/login", methods=["GET", "POST"])
def login():
    if session.get("admin_authenticated"):
        return redirect(url_for("admin.dashboard"))
    form = LoginForm()
    ip = client_ip()
    max_attempts = current_app.config.get("LOGIN_MAX_ATTEMPTS", 5)
    lockout = current_app.config.get("LOGIN_LOCKOUT_SECONDS", 600)
    with _failed_lock:
        count, first = _failed_logins.get(ip, (0, time.monotonic()))
        if time.monotonic() - first > lockout:
            count = 0
            _failed_logins.pop(ip, None)
    if request.method == "POST" and count >= max_attempts:
        flash("Too many failed sign-in attempts. Please wait a few minutes and try again.", "danger")
        return render_template("admin/login.html", form=form), 429
    if form.validate_on_submit():
        cfg = current_app.config
        user_ok = hmac.compare_digest(form.username.data.encode(), cfg["ADMIN_USERNAME"].encode())
        password, password_hash = cfg.get("ADMIN_PASSWORD", ""), cfg.get("ADMIN_PASSWORD_HASH", "")
        if password:  # a plaintext password, when set, intentionally overrides a stale hash
            pass_ok = hmac.compare_digest(form.password.data.encode(), password.encode())
        else:
            try:
                pass_ok = bool(password_hash) and check_password_hash(password_hash, form.password.data)
            except ValueError:
                pass_ok = False
        if user_ok and pass_ok:
            with _failed_lock:
                _failed_logins.pop(ip, None)
            target = safe_next(request.args.get("next"))
            session.clear()
            session["admin_authenticated"] = True
            session.permanent = True
            return redirect(target)
        with _failed_lock:
            prev_count, prev_first = _failed_logins.get(ip, (0, time.monotonic()))
            _failed_logins[ip] = (prev_count + 1, prev_first)
        current_app.logger.warning("Failed admin sign-in from %s", ip)
        flash("Invalid username or password.", "danger")
    return render_template("admin/login.html", form=form)


@admin.route("/logout", methods=["POST"])
@admin_required
def logout():
    require_action_form()
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("main.index"))


# --------------------------------------------------------------------------- dashboard

@admin.route("/")
@admin.route("")
@admin_required
def dashboard():
    since = utcnow() - timedelta(hours=24)
    stats = {
        "published": Article.query.filter(Article.is_published.is_(True)).count(),
        "drafts": Article.query.filter(Article.is_published.is_(False)).count(),
        "last_24h": Article.query.filter(Article.created_at >= since).count(),
        "categories": Category.query.count(),
        "sources": NewsSource.query.count(),
        "sources_enabled": NewsSource.query.filter(NewsSource.enabled.is_(True)).count(),
        "sources_failing": NewsSource.query.filter(NewsSource.enabled.is_(True), NewsSource.last_status == "Failed").count(),
        "views": db.session.query(func.coalesce(func.sum(Article.view_count), 0)).scalar(),
    }
    by_category = (db.session.query(Article.category, func.count(Article.id)).filter(Article.is_published.is_(True))
                   .group_by(Article.category).order_by(func.count(Article.id).desc()).all())
    names = dict(db.session.query(Category.slug, Category.name).all())
    from app import database_kind

    db_kind = database_kind(current_app.config["SQLALCHEMY_DATABASE_URI"])
    return render_template(
        "admin/dashboard.html", stats=stats, settings=all_settings(), db_kind=db_kind,
        db_fallback=current_app.config.get("DATABASE_FALLBACK"),
        status=db.session.get(ImportStatus, 1), next_run=next_run_estimate(),
        running=lock_holder(SYNC_LOCK), scheduler_active=scheduler_running(),
        recent_articles=Article.query.order_by(Article.created_at.desc(), Article.id.desc()).limit(8).all(),
        recent_runs=SyncRun.query.order_by(SyncRun.started_at.desc()).limit(6).all(),
        recent_errors=SyncLog.query.filter(SyncLog.level == "error").order_by(SyncLog.created_at.desc()).limit(5).all(),
        by_category=[(names.get(slug, slug.title()), slug, count) for slug, count in by_category],
    )


# --------------------------------------------------------------------------- articles

@admin.route("/articles")
@admin_required
def articles():
    query = Article.query
    q = request.args.get("q", "").strip()[:200]
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Article.title.ilike(like), Article.description.ilike(like), Article.source.ilike(like)))
    filters = {k: request.args.get(k, "").strip() for k in ("category", "source", "status", "origin")}
    if filters["category"]:
        query = query.filter(Article.category == filters["category"])
    if filters["source"]:
        query = query.filter(Article.source == filters["source"])
    if filters["status"] == "published":
        query = query.filter(Article.is_published.is_(True))
    elif filters["status"] == "draft":
        query = query.filter(Article.is_published.is_(False))
    elif filters["status"] == "featured":
        query = query.filter(Article.is_featured.is_(True))
    elif filters["status"] == "breaking":
        query = query.filter(Article.is_breaking.is_(True))
    if filters["origin"] in {"rss", "api", "manual"}:
        query = query.filter(Article.origin == filters["origin"])
    publishers = [p for (p,) in db.session.query(Article.source).distinct().order_by(Article.source)]
    return render_template("admin/articles.html", pagination=paginate(query.order_by(Article.published_at.desc(), Article.id.desc())),
                           q=q, filters=filters, categories=category_choices(), publishers=publishers)


def _apply_article_form(form, article):
    tz = local_tz()
    article.title = form.title.data.strip()
    article.description = (form.description.data or "").strip() or None
    article.content = (form.content.data or "").strip() or None
    article.category = form.category.data
    article.image_url = (form.image_url.data or "").strip() or None
    video = parse_video(form.video_url.data)
    article.video_url = video["url"] if video else None
    article.author = (form.author.data or "").strip() or None
    article.source = form.source.data.strip()
    article.is_published = form.is_published.data
    article.is_featured = form.is_featured.data
    article.is_breaking = form.is_breaking.data
    article.title_hash = title_fingerprint(article.title)
    if form.published_at.data:
        article.published_at = form.published_at.data.replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    elif not article.published_at:
        article.published_at = utcnow()
    external = (form.source_url.data or "").strip()
    if article.origin == "manual" or not article.id:
        article.source_url = external or f"local:{article.guid}"


@admin.route("/articles/new", methods=["GET", "POST"])
@admin_required
def article_new():
    form = ArticleForm()
    form.category.choices = category_choices()
    if request.method == "GET":
        form.source.data = current_app.config["SITE_NAME"]
        form.is_published.data = True
    if form.validate_on_submit():
        if form.source_url.data and Article.query.filter_by(source_url=form.source_url.data.strip()).first():
            form.source_url.errors.append("A story with this original URL already exists.")
        else:
            key = uuid.uuid4().hex
            article = Article(origin="manual", guid=f"manual:{key}", slug=article_slug(form.title.data, key))
            _apply_article_form(form, article)
            db.session.add(article)
            db.session.commit()
            cache.clear()
            flash("Story created.", "success")
            return redirect(url_for("admin.articles"))
    return render_template("admin/article_form.html", form=form, article=None)


@admin.route("/articles/<int:article_id>/edit", methods=["GET", "POST"])
@admin_required
def article_edit(article_id):
    article = db.get_or_404(Article, article_id)
    form = ArticleForm(obj=article)
    form.imported = article.origin != "manual"
    form.category.choices = category_choices()
    if article.category not in {slug for slug, _ in form.category.choices}:
        form.category.choices.append((article.category, article.category_name))
    if request.method == "GET":
        form.source_url.data = article.source_url if article.has_external_link else ""
        form.published_at.data = article.published_at.replace(tzinfo=timezone.utc).astimezone(local_tz()).replace(tzinfo=None)
    if form.validate_on_submit():
        new_url = (form.source_url.data or "").strip()
        clash = new_url and Article.query.filter(Article.source_url == new_url, Article.id != article.id).first()
        if clash:
            form.source_url.errors.append("Another story already uses this original URL.")
        else:
            _apply_article_form(form, article)
            if article.origin != "manual" and new_url:
                article.source_url = new_url
            db.session.commit()
            cache.clear()
            flash("Story updated.", "success")
            return redirect(url_for("admin.articles"))
    return render_template("admin/article_form.html", form=form, article=article)


@admin.route("/articles/<int:article_id>/toggle/<field>", methods=["POST"])
@admin_required
def article_toggle(article_id, field):
    require_action_form()
    if field not in {"published", "featured", "breaking"}:
        abort(404)
    article = db.get_or_404(Article, article_id)
    attr = f"is_{field}"
    setattr(article, attr, not getattr(article, attr))
    db.session.commit()
    cache.clear()
    flash(f"“{article.title[:60]}” {'marked' if getattr(article, attr) else 'unmarked'} as {field}.", "success")
    return back("admin.articles")


@admin.route("/article/<int:article_id>/delete", methods=["POST"])  # legacy URL
@admin.route("/articles/<int:article_id>/delete", methods=["POST"])
@admin_required
def article_delete(article_id):
    require_action_form()
    article = db.get_or_404(Article, article_id)
    db.session.delete(article)
    db.session.commit()
    cache.clear()
    flash("Story deleted.", "success")
    return back("admin.articles")


# --------------------------------------------------------------------------- categories

@admin.route("/categories", methods=["GET", "POST"])
@admin_required
def categories():
    form = CategoryForm()
    if form.validate_on_submit():
        slug = form.slug.data or slug_from(form.name.data)
        if Category.query.filter_by(slug=slug).first():
            form.slug.errors.append("A category with this slug already exists.")
        else:
            db.session.add(Category(name=form.name.data.strip(), slug=slug, description=form.description.data or None,
                                    sort_order=form.sort_order.data or 100, show_in_nav=form.show_in_nav.data,
                                    show_on_home=form.show_on_home.data))
            db.session.commit()
            cache.clear()
            flash("Category created.", "success")
            return redirect(url_for("admin.categories"))
    counts = dict(db.session.query(Article.category, func.count(Article.id)).group_by(Article.category).all())
    return render_template("admin/categories.html", form=form, counts=counts,
                           categories=Category.query.order_by(Category.sort_order, Category.name).all())


@admin.route("/categories/<int:category_id>/edit", methods=["GET", "POST"])
@admin_required
def category_edit(category_id):
    category = db.get_or_404(Category, category_id)
    form = CategoryForm(obj=category)
    delete_form = CategoryDeleteForm(prefix="del")
    delete_form.move_to.choices = [(s, n) for s, n in category_choices() if s != category.slug]
    if form.validate_on_submit():
        new_slug = form.slug.data or category.slug
        if new_slug != category.slug and Category.query.filter_by(slug=new_slug).first():
            form.slug.errors.append("A category with this slug already exists.")
        else:
            if new_slug != category.slug:
                Article.query.filter_by(category=category.slug).update({"category": new_slug}, synchronize_session=False)
                NewsSource.query.filter_by(category=category.slug).update({"category": new_slug}, synchronize_session=False)
            category.name, category.slug = form.name.data.strip(), new_slug
            category.description = form.description.data or None
            category.sort_order = form.sort_order.data or 100
            category.show_in_nav, category.show_on_home = form.show_in_nav.data, form.show_on_home.data
            db.session.commit()
            cache.clear()
            flash("Category updated.", "success")
            return redirect(url_for("admin.categories"))
    count = Article.query.filter_by(category=category.slug).count()
    return render_template("admin/category_form.html", form=form, delete_form=delete_form, category=category, count=count)


@admin.route("/categories/<int:category_id>/delete", methods=["POST"])
@admin_required
def category_delete(category_id):
    category = db.get_or_404(Category, category_id)
    form = CategoryDeleteForm(prefix="del")
    form.move_to.choices = [(s, n) for s, n in category_choices() if s != category.slug]
    if not form.validate_on_submit():
        flash("Choose a category to move the stories to.", "danger")
        return redirect(url_for("admin.category_edit", category_id=category.id))
    moved = Article.query.filter_by(category=category.slug).update({"category": form.move_to.data}, synchronize_session=False)
    NewsSource.query.filter_by(category=category.slug).update({"category": form.move_to.data}, synchronize_session=False)
    db.session.delete(category)
    db.session.commit()
    cache.clear()
    flash(f"Category deleted; {moved} stories moved.", "success")
    return redirect(url_for("admin.categories"))


# --------------------------------------------------------------------------- sources

@admin.route("/sources")
@admin_required
def sources():
    rows = NewsSource.query.order_by(NewsSource.enabled.desc(), NewsSource.publisher, NewsSource.name).all()
    return render_template("admin/sources.html", sources=rows, category_names=dict(category_choices()),
                           general_categories=GENERAL_CATEGORIES)


def _apply_source_form(form, source):
    source.name, source.publisher = form.name.data.strip(), form.publisher.data.strip()
    if source.url != form.url.data.strip() or source.provider != form.provider.data:
        source.etag = source.last_modified = None
    source.provider, source.url = form.provider.data, form.url.data.strip()
    source.category, source.auto_categorize = form.category.data, form.auto_categorize.data
    source.api_key_env = (form.api_key_env.data or "").strip() or None
    source.max_items, source.enabled = form.max_items.data, form.enabled.data
    source.notes = form.notes.data or None


def _source_url_taken(form, source_id=None):
    query = NewsSource.query.filter_by(provider=form.provider.data, url=form.url.data.strip())
    if source_id:
        query = query.filter(NewsSource.id != source_id)
    return query.first() is not None


@admin.route("/sources/new", methods=["GET", "POST"])
@admin_required
def source_new():
    form = SourceForm()
    form.category.choices = category_choices()
    if form.validate_on_submit():
        if _source_url_taken(form):
            form.url.errors.append("This feed is already configured.")
        else:
            source = NewsSource()
            _apply_source_form(form, source)
            db.session.add(source)
            db.session.commit()
            flash("Source added. Use “Test” to check the feed before the next sync.", "success")
            return redirect(url_for("admin.sources"))
    return render_template("admin/source_form.html", form=form, source=None)


@admin.route("/sources/<int:source_id>/edit", methods=["GET", "POST"])
@admin_required
def source_edit(source_id):
    source = db.get_or_404(NewsSource, source_id)
    form = SourceForm(obj=source)
    form.category.choices = category_choices()
    if form.validate_on_submit():
        if _source_url_taken(form, source.id):
            form.url.errors.append("Another source already uses this feed.")
        else:
            _apply_source_form(form, source)
            db.session.commit()
            flash("Source updated.", "success")
            return redirect(url_for("admin.sources"))
    return render_template("admin/source_form.html", form=form, source=source)


@admin.route("/sources/<int:source_id>/toggle", methods=["POST"])
@admin_required
def source_toggle(source_id):
    require_action_form()
    source = db.get_or_404(NewsSource, source_id)
    source.enabled = not source.enabled
    if source.enabled:
        source.failure_count = 0
    db.session.commit()
    flash(f"{source.name} {'enabled' if source.enabled else 'disabled'}.", "success")
    return redirect(url_for("admin.sources"))


@admin.route("/sources/<int:source_id>/test", methods=["POST"])
@admin_required
def source_test(source_id):
    require_action_form()
    source = db.get_or_404(NewsSource, source_id)
    saved_etag, saved_modified = source.etag, source.last_modified
    source.etag = source.last_modified = None  # force a full download for the test
    try:
        entries = fetch_source(source)
        sample = "; ".join(e["title"][:70] for e in entries[:3] if e.get("title"))
        with_images = sum(1 for e in entries if e.get("image"))
        flash(f"Test OK: {len(entries)} stories ({with_images} with images). Latest: {sample or '—'}", "success")
    except Exception as exc:
        flash(f"Test failed: {type(exc).__name__}: {exc}", "danger")
    finally:
        db.session.rollback()  # a test never changes stored state
        source = db.session.get(NewsSource, source_id)
        source.etag, source.last_modified = saved_etag, saved_modified
    return redirect(url_for("admin.sources"))


@admin.route("/sources/<int:source_id>/sync", methods=["POST"])
@admin_required
def source_sync(source_id):
    require_action_form()
    source = db.get_or_404(NewsSource, source_id)
    flash_sync_result(run_sync(trigger="manual", source_ids=[source.id]))
    return redirect(url_for("admin.sources"))


@admin.route("/sources/<int:source_id>/delete", methods=["POST"])
@admin_required
def source_delete(source_id):
    require_action_form()
    source = db.get_or_404(NewsSource, source_id)
    Article.query.filter_by(source_id=source.id).update({"source_id": None}, synchronize_session=False)
    SyncLog.query.filter_by(source_id=source.id).update({"source_id": None}, synchronize_session=False)
    db.session.delete(source)
    db.session.commit()
    flash("Source deleted. Its previously imported stories were kept.", "success")
    return redirect(url_for("admin.sources"))


# --------------------------------------------------------------------------- synchronization

@admin.route("/sync", methods=["GET", "POST"])
@admin.route("/status", methods=["GET"])  # legacy URL
@admin_required
def sync():
    form = SyncSettingsForm()
    if request.method == "GET":
        current = all_settings()
        form.auto_sync_enabled.data = current["auto_sync_enabled"]
        form.sync_interval_minutes.data = current["sync_interval_minutes"]
        form.image_lookup_enabled.data = current["image_lookup_enabled"]
    elif form.validate_on_submit():
        set_setting("auto_sync_enabled", form.auto_sync_enabled.data)
        set_setting("sync_interval_minutes", form.sync_interval_minutes.data)
        set_setting("image_lookup_enabled", form.image_lookup_enabled.data)
        flash("Synchronization settings saved.", "success")
        return redirect(url_for("admin.sync"))
    return render_template("admin/sync.html", form=form, settings=all_settings(), status=db.session.get(ImportStatus, 1),
                           running=lock_holder(SYNC_LOCK), scheduler_active=scheduler_running(), next_run=next_run_estimate(),
                           cron_configured=bool(current_app.config.get("CRON_SECRET")),
                           pagination=paginate(SyncRun.query.order_by(SyncRun.started_at.desc())))


@admin.route("/sync/run", methods=["POST"])
@admin.route("/import", methods=["POST"])  # legacy URL
@admin_required
def sync_run():
    require_action_form()
    flash_sync_result(run_sync(trigger="manual"))
    return back("admin.sync")


@admin.route("/sync/<int:run_id>")
@admin_required
def sync_detail(run_id):
    run = db.get_or_404(SyncRun, run_id)
    return render_template("admin/sync_detail.html", run=run, logs=run.logs.order_by(SyncLog.id).all())


@admin.route("/logs")
@admin_required
def logs():
    query = SyncLog.query
    level = request.args.get("level", "")
    if level in {"info", "warning", "error"}:
        query = query.filter(SyncLog.level == level)
    source_id = request.args.get("source", type=int)
    if source_id:
        query = query.filter(SyncLog.source_id == source_id)
    return render_template("admin/logs.html", pagination=paginate(query.order_by(SyncLog.created_at.desc(), SyncLog.id.desc())),
                           level=level, source_id=source_id,
                           sources=NewsSource.query.order_by(NewsSource.name).all())
