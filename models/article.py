from datetime import datetime, timezone

from . import db


def utcnow():
    """Naive UTC timestamp (all datetimes are stored as UTC)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Article(db.Model):
    __tablename__ = "articles"
    __table_args__ = (
        db.Index("ix_articles_published_feed", "is_published", "published_at"),
        db.Index("ix_articles_category_published", "category", "published_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(500), nullable=False, index=True)
    slug = db.Column(db.String(550), nullable=False, unique=True, index=True)
    description = db.Column(db.Text)  # short excerpt supplied by the feed/API
    content = db.Column(db.Text)  # only used for articles written in the admin
    image_url = db.Column(db.Text)
    video_url = db.Column(db.Text)  # Instagram / YouTube / TikTok / Facebook link, embedded on the page
    image_checked_at = db.Column(db.DateTime)  # when /img/<id> last looked for a missing image
    author = db.Column(db.String(200))
    source = db.Column(db.String(120), nullable=False, default="NBC News", index=True)  # publisher name
    source_id = db.Column(db.Integer, db.ForeignKey("news_sources.id", ondelete="SET NULL"), index=True)
    source_url = db.Column(db.Text, nullable=False, unique=True)
    origin = db.Column(db.String(20), nullable=False, default="rss")  # rss | api | manual
    category = db.Column(db.String(80), nullable=False, index=True)  # Category.slug
    published_at = db.Column(db.DateTime, nullable=False, index=True)
    guid = db.Column(db.String(700), unique=True, index=True)
    title_hash = db.Column(db.String(40), index=True)
    is_published = db.Column(db.Boolean, nullable=False, default=True)
    is_featured = db.Column(db.Boolean, nullable=False, default=False)
    is_breaking = db.Column(db.Boolean, nullable=False, default=False)
    view_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    feed_source = db.relationship("NewsSource", back_populates="articles", lazy="select")
    category_ref = db.relationship(
        "Category", primaryjoin="foreign(Article.category) == Category.slug",
        viewonly=True, lazy="joined")

    @property
    def category_name(self):
        return self.category_ref.name if self.category_ref else (self.category or "").replace("-", " ").title()

    @property
    def is_manual(self):
        return self.origin == "manual"

    @property
    def needs_image_lookup(self):
        """No image from the feed yet, and the publisher's page hasn't been checked."""
        return not self.image_url and not self.image_checked_at and self.has_external_link

    @property
    def has_external_link(self):
        return bool(self.source_url) and self.source_url.startswith(("http://", "https://"))

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "slug": self.slug,
            "description": self.description or "",
            "image_url": self.image_url,
            "video_url": self.video_url,
            "author": self.author,
            "source": self.source,
            "category": self.category_name,
            "category_slug": self.category,
            "published_at": self.published_at.isoformat() + "Z",
            "updated_at": self.updated_at.isoformat() + "Z" if self.updated_at else None,
            "source_url": self.source_url if self.has_external_link else None,
            "article_url": f"/article/{self.slug}",
            "is_breaking": bool(self.is_breaking),
            "is_featured": bool(self.is_featured),
            "view_count": self.view_count or 0,
        }


class ImportStatus(db.Model):
    """Single-row summary of the most recent synchronization (legacy, kept for compatibility)."""
    __tablename__ = "import_status"
    id = db.Column(db.Integer, primary_key=True, default=1)
    last_attempt_at = db.Column(db.DateTime)
    last_success_at = db.Column(db.DateTime)
    last_added = db.Column(db.Integer, default=0)
    last_found = db.Column(db.Integer, default=0)
    last_duplicates = db.Column(db.Integer, default=0)
    last_failed = db.Column(db.Integer, default=0)
    last_status = db.Column(db.String(30), default="Never run")
    last_error = db.Column(db.Text)
