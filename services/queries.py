"""Reusable, optimized read queries for pages and the JSON API."""
from datetime import timedelta

from sqlalchemy import func, or_

from models import Article, Category, NewsSource, db, utcnow
from services import cache

NEWEST = (Article.published_at.desc(), Article.id.desc())


def published():
    return Article.query.filter(Article.is_published.is_(True))


def latest(limit=10, exclude_ids=()):
    query = published()
    if exclude_ids:
        query = query.filter(Article.id.notin_(list(exclude_ids)))
    return query.order_by(*NEWEST).limit(limit).all()


def breaking(limit=6):
    since = utcnow() - timedelta(hours=24)
    return (published().filter(Article.is_breaking.is_(True), Article.published_at >= since)
            .order_by(*NEWEST).limit(limit).all())


def featured(limit=5):
    """Editor-featured stories first, then the newest stories that have images."""
    since = utcnow() - timedelta(days=3)
    picks = (published().filter(Article.is_featured.is_(True), Article.published_at >= since)
             .order_by(*NEWEST).limit(limit).all())
    if len(picks) < limit:
        more = (published().filter(Article.image_url.isnot(None), Article.id.notin_([a.id for a in picks] or [0]))
                .order_by(*NEWEST).limit(limit - len(picks)).all())
        picks += more
    if len(picks) < limit:
        picks += latest(limit - len(picks), exclude_ids=[a.id for a in picks])
    return picks


def trending(limit=6, hours=48, exclude_ids=()):
    """Most viewed recent stories. Returns ``[]`` until readers have viewed stories."""
    since = utcnow() - timedelta(hours=hours)
    query = published().filter(Article.published_at >= since, Article.view_count > 0)
    if exclude_ids:
        query = query.filter(Article.id.notin_(list(exclude_ids)))
    return query.order_by(Article.view_count.desc(), *NEWEST).limit(limit).all()


def popular(limit=6, days=30):
    since = utcnow() - timedelta(days=days)
    return (published().filter(Article.published_at >= since, Article.view_count > 0)
            .order_by(Article.view_count.desc(), *NEWEST).limit(limit).all())


def related(article, limit=4):
    query = published().filter(Article.id != article.id)
    same = query.filter(Article.category == article.category).order_by(*NEWEST).limit(limit).all()
    if len(same) < limit:
        same += query.filter(Article.id.notin_([a.id for a in same] or [0])).order_by(*NEWEST).limit(limit - len(same)).all()
    return same


def search(q="", category=None, source=None):
    query = published()
    q = (q or "").strip()[:200]
    if q:
        terms = [t for t in q.split() if t][:8]
        for term in terms:
            like = f"%{term.replace('%', '').replace('_', '')}%"
            query = query.filter(or_(Article.title.ilike(like), Article.description.ilike(like),
                                     Article.category.ilike(like), Article.source.ilike(like)))
    if category:
        query = query.filter(Article.category == category)
    if source:
        query = query.filter(Article.source == source)
    return query.order_by(*NEWEST)


def nav_categories():
    """Plain dicts (safe to cache across requests) for categories that have stories."""
    def produce():
        counts = dict(db.session.query(Article.category, func.count(Article.id))
                      .filter(Article.is_published.is_(True)).group_by(Article.category).all())
        rows = Category.query.order_by(Category.sort_order, Category.name).all()
        return [{"slug": c.slug, "name": c.name, "description": c.description, "count": counts.get(c.slug, 0),
                 "show_in_nav": c.show_in_nav, "show_on_home": c.show_on_home} for c in rows]
    return cache.cached("nav_categories", 60, produce)


def publishers():
    def produce():
        rows = (db.session.query(Article.source, func.count(Article.id)).filter(Article.is_published.is_(True))
                .group_by(Article.source).order_by(func.count(Article.id).desc()).all())
        return [{"name": name, "count": count} for name, count in rows]
    return cache.cached("publishers", 120, produce)


def home_sections(per_section=4, exclude_ids=()):
    sections = []
    for category in nav_categories():
        if not category["show_on_home"] or category["count"] == 0:
            continue
        query = published().filter(Article.category == category["slug"])
        if exclude_ids:
            query = query.filter(Article.id.notin_(list(exclude_ids)))
        items = query.order_by(*NEWEST).limit(per_section).all()
        if items:
            sections.append({"category": category, "articles": items})
    return sections


def enabled_publishers():
    return [name for (name,) in db.session.query(NewsSource.publisher).filter(NewsSource.enabled.is_(True)).distinct()]
