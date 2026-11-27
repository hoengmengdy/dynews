"""News synchronization engine.

``run_sync`` fetches every enabled source, deduplicates entries, categorizes
them and stores new articles. It is protected by a database lease lock so the
scheduler, cron endpoint, admin button and CLI never run overlapping jobs, even
across multiple workers or servers.

Run manually with ``python -m services.rss_service``.
"""
import hashlib
import logging
import re
import time
from datetime import timedelta

from flask import current_app
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from models import Article, Category, ImportStatus, NewsSource, SyncLog, SyncRun, db, utcnow
from services import cache
from services.categorizer import categorize
from services.fetchers import (NotModified, clean_html, fetch_source, lookup_page_image, parse_rss,  # noqa: F401
                               safe_url, truncate_words, upgrade_image_url)
from services.locks import acquire_lock, extend_lock, release_lock
from services.migrations import title_fingerprint
from services.settings import get_setting

log = logging.getLogger(__name__)

SYNC_LOCK = "news-sync"
# Only explicit breaking markers: "live updates" is also used for shopping and sports blogs.
BREAKING_RE = re.compile(r"^\s*(breaking( news)?|just in|developing)\b|\bbreaking news\b", re.IGNORECASE)
DUPLICATE_TITLE_WINDOW = timedelta(days=3)


def slugify(value):
    base = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:480] or "story"
    return f"{base}-{hashlib.sha1(value.encode('utf-8')).hexdigest()[:8]}"


def article_slug(title, unique_key):
    base = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:90].rstrip("-") or "story"
    return f"{base}-{hashlib.sha1(unique_key.encode('utf-8')).hexdigest()[:8]}"


def _category_slugs():
    return {slug for (slug,) in db.session.query(Category.slug)}


def _ensure_category(slug, known):
    if slug not in known:
        db.session.add(Category(slug=slug, name=slug.replace("-", " ").title(), sort_order=500))
        db.session.commit()
        known.add(slug)


def import_entries(entries, source, category=None, image_lookups=0, stats=None):
    """Store new entries. ``source`` is a NewsSource or a publisher name."""
    stats = stats or {"found": 0, "added": 0, "duplicates": 0, "failed": 0}
    is_model = isinstance(source, NewsSource)
    publisher = source.publisher if is_model else str(source)
    default_category = (category or (source.category if is_model else "top")).lower()
    auto = source.auto_categorize if is_model else True
    origin = "rss" if not is_model or source.provider == "rss" else "api"
    max_items = source.max_items if is_model and source.max_items else 100
    summary_limit = int(current_app.config.get("SUMMARY_MAX_CHARS", 600))
    entries = entries[:max_items]
    stats["found"] += len(entries)

    # Batch duplicate lookups instead of one query per entry.
    guids = {e["guid"] for e in entries if e.get("guid")}
    links = {e["link"] for e in entries if e.get("link")}
    hashes = {title_fingerprint(e.get("title")) for e in entries} - {None}
    existing = Article.query.with_entities(Article.guid, Article.source_url).filter(
        or_(Article.guid.in_(guids or {""}), Article.source_url.in_(links or {""}))).all()
    seen_guids = {g for g, _ in existing if g}
    seen_links = {u for _, u in existing if u}
    cutoff = utcnow() - DUPLICATE_TITLE_WINDOW
    seen_hashes = {h for (h,) in db.session.query(Article.title_hash).filter(
        Article.title_hash.in_(hashes or {""}), or_(Article.created_at >= cutoff, Article.published_at >= cutoff))}

    known_categories = _category_slugs()
    now = utcnow()
    for entry in entries:
        title, link = entry.get("title"), entry.get("link")
        if not title or not link:
            stats["failed"] += 1
            log.error("Skipping entry with missing title or valid link: %r", entry.get("guid") or "unknown")
            continue
        guid = (entry.get("guid") or link)[:700]
        fingerprint = title_fingerprint(title)
        if guid in seen_guids or link in seen_links or (fingerprint and fingerprint in seen_hashes):
            stats["duplicates"] += 1
            continue
        summary = truncate_words(entry.get("summary") or "", summary_limit)
        image = upgrade_image_url(entry.get("image"))
        if not image and image_lookups > 0:
            image_lookups -= 1
            image = safe_url(lookup_page_image(link))
        published = entry.get("published") or now
        if published > now + timedelta(minutes=10):
            published = now  # guard against feeds with wrong time zones
        slug_category = categorize(default_category, title, summary, entry.get("tags"), auto=auto, allowed=known_categories)
        _ensure_category(slug_category, known_categories)
        article = Article(
            title=title[:500], slug=article_slug(title, guid), description=summary or None,
            image_url=image, author=entry.get("author"), source=publisher[:120],
            source_id=source.id if is_model else None, source_url=link, origin=origin,
            category=slug_category, published_at=published, guid=guid, title_hash=fingerprint,
            is_breaking=bool(BREAKING_RE.search(title)) and (now - published) < timedelta(hours=6),
        )
        db.session.add(article)
        try:
            db.session.commit()
            stats["added"] += 1
            seen_guids.add(guid); seen_links.add(link)
            if fingerprint:
                seen_hashes.add(fingerprint)
            log.info("Inserted article: %s", title)
        except IntegrityError as exc:
            db.session.rollback()
            stats["duplicates"] += 1
            log.info("Duplicate prevented by database constraint: %s (%s)", title, exc.orig)
        except Exception:
            db.session.rollback()
            stats["failed"] += 1
            log.exception("Database insertion failed for article: %s", title)
    return stats


def import_feed_content(content, source, category, detailed=False):
    """Parse raw RSS/Atom content and import it (used by tests and tools)."""
    feed_title, entries = parse_rss(content)
    stats = import_entries(entries, source, category)
    stats["feed_title"] = feed_title
    if stats["added"]:
        cache.clear()
    return stats if detailed else stats["added"]


def _record(run, level, message, source=None):
    getattr(log, "warning" if level == "warning" else level)("%s%s", f"[{source.name}] " if source else "", message)
    db.session.add(SyncLog(run_id=run.id if run else None, source_id=source.id if source else None,
                           source_name=source.name if source else None, level=level, message=message[:4000]))


def _should_skip(source, trigger, interval_minutes, now):
    """Back off from sources that keep failing (scheduled runs only)."""
    if trigger not in {"scheduler", "cron", "request"} or source.failure_count < 3 or not source.last_fetched_at:
        return False
    wait = min(interval_minutes * 2 ** (source.failure_count - 2), 360)
    return now - source.last_fetched_at < timedelta(minutes=wait)


def _prune_history():
    cutoff = utcnow() - timedelta(days=int(current_app.config.get("LOG_RETENTION_DAYS", 30)))
    SyncLog.query.filter(SyncLog.created_at < cutoff).delete(synchronize_session=False)
    SyncRun.query.filter(SyncRun.started_at < cutoff, SyncRun.status != "running").delete(synchronize_session=False)
    db.session.commit()


def run_sync(trigger="manual", source_ids=None, lookup_images=None, deadline_seconds=None, only_if_due=False):
    """Synchronize enabled sources. Returns a result dict; never raises for feed errors."""
    cfg = current_app.config
    lock_ttl = int(cfg.get("SYNC_LOCK_SECONDS", 900))
    owner = acquire_lock(SYNC_LOCK, lock_ttl)
    if not owner:
        log.info("Sync skipped (%s): another synchronization is already running", trigger)
        return {"found": 0, "added": 0, "duplicates": 0, "failed": 0, "skipped": True,
                "reason": "A synchronization is already running.", "errors": [], "feeds": [], "run_id": None}
    if only_if_due:
        # Re-check under the lock so two workers that ticked together cannot both run.
        from services.scheduler import sync_due
        due, reason = sync_due()
        if not due:
            release_lock(SYNC_LOCK, owner)
            return {"found": 0, "added": 0, "duplicates": 0, "failed": 0, "skipped": True,
                    "reason": reason, "errors": [], "feeds": [], "run_id": None}
    started = time.monotonic()
    run = SyncRun(trigger=trigger, status="running")
    db.session.add(run)
    status = db.session.get(ImportStatus, 1) or ImportStatus(id=1)
    status.last_attempt_at = utcnow()
    db.session.add(status)
    db.session.commit()
    totals = {"found": 0, "added": 0, "duplicates": 0, "failed": 0}
    errors, feed_results = [], []
    try:
        query = NewsSource.query
        query = query.filter(NewsSource.id.in_(source_ids)) if source_ids else query.filter(NewsSource.enabled.is_(True))
        sources = query.order_by(NewsSource.last_fetched_at.asc().nullsfirst(), NewsSource.id).all()
        run.sources_total = len(sources)
        db.session.commit()
        if lookup_images is None:
            lookup_images = get_setting("image_lookup_enabled")
        lookup_budget = int(cfg.get("IMAGE_LOOKUP_LIMIT", 6)) if lookup_images else 0
        interval = get_setting("sync_interval_minutes")
        if not sources:
            _record(run, "warning", "No enabled news sources are configured.")
        for source in sources:
            now = utcnow()
            if deadline_seconds and time.monotonic() - started > deadline_seconds:
                _record(run, "warning", "Time budget reached; remaining sources will be fetched on the next run.")
                break
            if _should_skip(source, trigger, interval, now):
                _record(run, "info", f"Skipped after {source.failure_count} consecutive failures (backing off).", source)
                continue
            source.last_fetched_at = now
            stats = {"found": 0, "added": 0, "duplicates": 0, "failed": 0}
            try:
                entries = fetch_source(source)
                import_entries(entries, source, image_lookups=lookup_budget, stats=stats)
                source.last_status = "Success"
                source.last_success_at = utcnow()
                source.last_error = None
                source.failure_count = 0
                source.total_imported = (source.total_imported or 0) + stats["added"]
                _record(run, "info", f"{stats['found']} found, {stats['added']} new, {stats['duplicates']} duplicates, {stats['failed']} invalid.", source)
            except NotModified:
                source.last_status = "Not modified"
                source.last_success_at = utcnow()
                source.last_error = None
                source.failure_count = 0
                _record(run, "info", "Feed not modified since the last fetch.", source)
            except Exception as exc:
                db.session.rollback()
                source = db.session.get(NewsSource, source.id)
                source.last_fetched_at = now
                message = f"{source.name} ({source.url}): {type(exc).__name__}: {exc}"
                errors.append(message)
                stats["failed"] += 1
                run.sources_failed += 1
                source.last_status = "Failed"
                source.last_error = f"{type(exc).__name__}: {exc}"[:2000]
                source.failure_count = (source.failure_count or 0) + 1
                _record(run, "error", f"Fetch failed: {type(exc).__name__}: {exc}", source)
                log.debug("Fetch failure details", exc_info=True)
            for key in totals:
                totals[key] += stats[key]
            feed_results.append({**stats, "source": source.publisher, "name": source.name,
                                 "category": source.category, "url": source.url})
            db.session.commit()
            extend_lock(SYNC_LOCK, owner, lock_ttl)
        run.found, run.added = totals["found"], totals["added"]
        run.duplicates, run.failed = totals["duplicates"], totals["failed"]
        if not errors:
            run.status = "success"
        else:
            run.status = "partial" if run.sources_failed < max(run.sources_total, 1) else "failed"
        run.error = "\n".join(errors) or None
        run.finished_at = utcnow()
        status = db.session.get(ImportStatus, 1)
        status.last_added, status.last_found = totals["added"], totals["found"]
        status.last_duplicates, status.last_failed = totals["duplicates"], totals["failed"]
        status.last_error = run.error
        status.last_status = {"success": "Success", "partial": "Partial failure", "failed": "Failed"}[run.status]
        if run.status != "failed":
            status.last_success_at = run.finished_at
        _record(run, "info" if run.status == "success" else "warning",
                f"Sync {run.status} ({trigger}): {totals['found']} found, {totals['added']} new, "
                f"{totals['duplicates']} duplicates, {len(errors)} source errors in {run.duration_seconds}s.")
        db.session.commit()
        _prune_history()
    except Exception as exc:  # unexpected failure: record it, never leave the run "running"
        db.session.rollback()
        log.exception("Synchronization crashed")
        run = db.session.get(SyncRun, run.id)
        run.status, run.finished_at = "failed", utcnow()
        run.error = f"{type(exc).__name__}: {exc}"
        errors.append(run.error)
        db.session.commit()
    finally:
        release_lock(SYNC_LOCK, owner)
        if totals["added"]:
            cache.clear()
    return {**totals, "skipped": False, "errors": errors, "feeds": feed_results, "run_id": run.id,
            "status": run.status}


def fetch_and_store_news(force=False, trigger="manual"):
    """Backward-compatible entry point. Non-forced calls honour ``RSS_CACHE_SECONDS``."""
    if not force:
        status = db.session.get(ImportStatus, 1)
        window = current_app.config.get("RSS_CACHE_SECONDS", 600)
        if status and status.last_attempt_at and (utcnow() - status.last_attempt_at).total_seconds() < window:
            return {"found": 0, "added": 0, "duplicates": 0, "failed": 0, "skipped": True, "errors": [], "feeds": []}
    return run_sync(trigger=trigger)


if __name__ == "__main__":
    from app import create_app

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    application = create_app()
    with application.app_context():
        print(f"{application.config['SITE_NAME']} news importer\n" + "=" * 30)
        result = run_sync(trigger="cli")
        if result["skipped"]:
            print(result["reason"])
        for feed in result["feeds"]:
            print(f"\n{feed['name']}\nFeed: {feed['url']}\nFound: {feed['found']}  New: {feed['added']}  "
                  f"Duplicates: {feed['duplicates']}  Failed: {feed['failed']}")
        if result["errors"]:
            print("\nErrors:\n" + "\n".join(result["errors"]))
        print(f"\nDone. Found: {result['found']}, New: {result['added']}, Duplicates: {result['duplicates']}, Failed: {result['failed']}")
