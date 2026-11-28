"""Idempotent, additive schema migrations and first-run seeding.

``db.create_all()`` creates missing tables but never alters existing ones, so
columns added after the first release are applied here with ``ALTER TABLE ...
ADD COLUMN``. Every step checks the live schema first, so it is safe to run on
every start (including serverless cold starts) and on SQLite or PostgreSQL.
"""
import hashlib
import logging
import re

from sqlalchemy import inspect, text

from config import DEFAULT_CATEGORIES, DEFAULT_SOURCES
from models import Article, Category, NewsSource, db

log = logging.getLogger(__name__)

# column name -> (SQLite definition, PostgreSQL definition)
ADDITIVE_COLUMNS = {
    "import_status": {
        "last_found": ("INTEGER DEFAULT 0", "INTEGER DEFAULT 0"),
        "last_duplicates": ("INTEGER DEFAULT 0", "INTEGER DEFAULT 0"),
        "last_failed": ("INTEGER DEFAULT 0", "INTEGER DEFAULT 0"),
        "last_status": ("VARCHAR(30) DEFAULT 'Never run'", "VARCHAR(30) DEFAULT 'Never run'"),
    },
    "articles": {
        "content": ("TEXT", "TEXT"),
        "video_url": ("TEXT", "TEXT"),
        "image_checked_at": ("DATETIME", "TIMESTAMP"),
        "author": ("VARCHAR(200)", "VARCHAR(200)"),
        "source_id": ("INTEGER", "INTEGER"),
        "origin": ("VARCHAR(20) NOT NULL DEFAULT 'rss'", "VARCHAR(20) NOT NULL DEFAULT 'rss'"),
        "title_hash": ("VARCHAR(40)", "VARCHAR(40)"),
        "is_published": ("BOOLEAN NOT NULL DEFAULT 1", "BOOLEAN NOT NULL DEFAULT TRUE"),
        "is_featured": ("BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT FALSE"),
        "is_breaking": ("BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT FALSE"),
        "view_count": ("INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
    },
}

INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_articles_published_feed ON articles (is_published, published_at)",
    "CREATE INDEX IF NOT EXISTS ix_articles_category_published ON articles (category, published_at)",
    "CREATE INDEX IF NOT EXISTS ix_articles_title_hash ON articles (title_hash)",
    "CREATE INDEX IF NOT EXISTS ix_articles_source_id ON articles (source_id)",
]


def title_fingerprint(title):
    normalized = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest() if normalized else None


def apply_migrations():
    engine = db.engine
    dialect = engine.dialect.name
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    added_title_hash = False
    with engine.begin() as conn:
        for table, columns in ADDITIVE_COLUMNS.items():
            if table not in tables:
                continue
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, (sqlite_def, pg_def) in columns.items():
                if name in existing:
                    continue
                definition = sqlite_def if dialect == "sqlite" else pg_def
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}"))
                log.info("Migration: added %s.%s", table, name)
                added_title_hash |= (table == "articles" and name == "title_hash")
        if "articles" in tables:
            for statement in INDEXES:
                conn.execute(text(statement))
    if added_title_hash:
        backfill_title_hashes()


def backfill_title_hashes():
    rows = Article.query.filter(Article.title_hash.is_(None)).all()
    for article in rows:
        article.title_hash = title_fingerprint(article.title)
    db.session.commit()
    log.info("Migration: backfilled %d title fingerprints", len(rows))


def seed_defaults():
    """Create default categories/sources the first time, and categories used by existing articles."""
    known = {c.slug for c in Category.query.all()}
    for position, (slug, name, description) in enumerate(DEFAULT_CATEGORIES):
        if slug not in known:
            db.session.add(Category(slug=slug, name=name, description=description, sort_order=(position + 1) * 10))
            known.add(slug)
    for (slug,) in db.session.query(Article.category).distinct():
        if slug and slug not in known:
            db.session.add(Category(slug=slug, name=slug.replace("-", " ").title(), sort_order=500))
            known.add(slug)
    if NewsSource.query.count() == 0:
        for item in DEFAULT_SOURCES:
            db.session.add(NewsSource(name=item["name"], publisher=item["publisher"], provider="rss",
                                      url=item["url"], category=item["category"], enabled=item["enabled"],
                                      notes=item.get("notes")))
    db.session.commit()


def repair_data():
    """One-off data fixes; each statement is idempotent."""
    # Guardian image URLs are signed; an earlier version rewrote width=... to 1200,
    # which invalidates the signature (HTTP 401). 700 is the largest rendition the
    # Guardian feed provides, i.e. the URL that was originally imported.
    db.session.execute(text(
        "UPDATE articles SET image_url = REPLACE(image_url, 'width=1200', 'width=700') "
        "WHERE image_url LIKE 'https://i.guim.co.uk/%' AND image_url LIKE '%width=1200%'"))
    db.session.commit()


def ensure_schema():
    apply_migrations()
    seed_defaults()
    repair_data()
