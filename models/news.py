from .article import utcnow
from . import db


class Category(db.Model):
    __tablename__ = "categories"
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), nullable=False, unique=True, index=True)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.String(300))
    sort_order = db.Column(db.Integer, nullable=False, default=100)
    show_in_nav = db.Column(db.Boolean, nullable=False, default=True)
    show_on_home = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class NewsSource(db.Model):
    __tablename__ = "news_sources"
    __table_args__ = (db.UniqueConstraint("provider", "url", name="uq_news_sources_provider_url"),)

    PROVIDERS = {
        "rss": "RSS / Atom feed",
        "guardian": "The Guardian Open Platform API",
        "newsapi": "NewsAPI.org API",
    }

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    publisher = db.Column(db.String(120), nullable=False)  # shown as the article source
    provider = db.Column(db.String(20), nullable=False, default="rss")
    url = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(80), nullable=False, default="top")  # default Category.slug
    auto_categorize = db.Column(db.Boolean, nullable=False, default=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    api_key_env = db.Column(db.String(80))  # name of the env var holding the API key
    max_items = db.Column(db.Integer, nullable=False, default=30)
    notes = db.Column(db.Text)
    etag = db.Column(db.String(300))
    last_modified = db.Column(db.String(120))
    last_fetched_at = db.Column(db.DateTime)
    last_success_at = db.Column(db.DateTime)
    last_status = db.Column(db.String(30), default="Never run")
    last_error = db.Column(db.Text)
    failure_count = db.Column(db.Integer, nullable=False, default=0)
    total_imported = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    articles = db.relationship("Article", back_populates="feed_source", passive_deletes=True, lazy="dynamic")

    @property
    def provider_label(self):
        return self.PROVIDERS.get(self.provider, self.provider)


class SyncRun(db.Model):
    __tablename__ = "sync_runs"
    id = db.Column(db.Integer, primary_key=True)
    trigger = db.Column(db.String(20), nullable=False, default="manual")  # scheduler | manual | cron | request | cli | startup
    status = db.Column(db.String(30), nullable=False, default="running")  # running | success | partial | failed
    started_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    finished_at = db.Column(db.DateTime)
    sources_total = db.Column(db.Integer, nullable=False, default=0)
    sources_failed = db.Column(db.Integer, nullable=False, default=0)
    found = db.Column(db.Integer, nullable=False, default=0)
    added = db.Column(db.Integer, nullable=False, default=0)
    duplicates = db.Column(db.Integer, nullable=False, default=0)
    failed = db.Column(db.Integer, nullable=False, default=0)
    error = db.Column(db.Text)

    logs = db.relationship("SyncLog", back_populates="run", cascade="all, delete-orphan", passive_deletes=True, lazy="dynamic")

    @property
    def duration_seconds(self):
        if not self.finished_at:
            return None
        return round((self.finished_at - self.started_at).total_seconds(), 1)


class SyncLog(db.Model):
    __tablename__ = "sync_logs"
    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey("sync_runs.id", ondelete="CASCADE"), index=True)
    source_id = db.Column(db.Integer, db.ForeignKey("news_sources.id", ondelete="SET NULL"), index=True)
    source_name = db.Column(db.String(160))
    level = db.Column(db.String(10), nullable=False, default="info", index=True)  # info | warning | error
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    run = db.relationship("SyncRun", back_populates="logs")


class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class JobLock(db.Model):
    """Lease-based lock shared by every worker/process that uses the same database."""
    __tablename__ = "job_locks"
    name = db.Column(db.String(80), primary_key=True)
    owner = db.Column(db.String(160))
    acquired_at = db.Column(db.DateTime)
    expires_at = db.Column(db.DateTime, nullable=False)
