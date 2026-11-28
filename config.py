"""Application configuration.

Every sensitive or deployment-specific value is read from environment variables
(optionally loaded from a local ``.env`` file). Nothing secret is hard-coded.
"""
import os
from datetime import timedelta

from dotenv import load_dotenv

load_dotenv()


def env_value(name, default):
    """Return the default when an environment variable is missing or blank."""
    return os.getenv(name, "").strip() or default


def env_bool(name, default=False):
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def env_int(name, default, minimum=None, maximum=None):
    try:
        value = int(env_value(name, str(default)))
    except ValueError:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


IS_VERCEL = bool(os.getenv("VERCEL"))

# Backwards-compatible NBC feed overrides.
RSS_FEEDS = {
    "top": env_value("NBC_TOP_RSS", "https://feeds.nbcnews.com/nbcnews/public/news"),
    "world": env_value("NBC_WORLD_RSS", "https://feeds.nbcnews.com/nbcnews/public/world"),
    "politics": env_value("NBC_POLITICS_RSS", "https://feeds.nbcnews.com/nbcnews/public/politics"),
}

# Kept for compatibility with code that imported NEWS_SOURCES directly.
NEWS_SOURCES = {"NBC News": {"provider": "rss", "feeds": RSS_FEEDS}}

# Sources seeded into the database the first time the app starts with an empty
# ``news_sources`` table. Afterwards they are managed from the admin dashboard.
# Only NBC News (the publisher this site already used) is enabled by default;
# the other publishers are added disabled so an administrator can review each
# publisher's RSS terms before switching them on.
_NBC_TERMS = "Headline, summary and thumbnail only, with attribution and a link to nbcnews.com."
_REVIEW = "Review this publisher's RSS terms of use before enabling it on an ad-supported site."
DEFAULT_SOURCES = [
    {"name": "NBC News · Top Stories", "publisher": "NBC News", "url": RSS_FEEDS["top"], "category": "top", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · World", "publisher": "NBC News", "url": RSS_FEEDS["world"], "category": "world", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · Politics", "publisher": "NBC News", "url": RSS_FEEDS["politics"], "category": "politics", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · Business", "publisher": "NBC News", "url": "https://feeds.nbcnews.com/nbcnews/public/business", "category": "business", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · Health", "publisher": "NBC News", "url": "https://feeds.nbcnews.com/nbcnews/public/health", "category": "health", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · Science", "publisher": "NBC News", "url": "https://feeds.nbcnews.com/nbcnews/public/science", "category": "science", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · Tech", "publisher": "NBC News", "url": "https://feeds.nbcnews.com/nbcnews/public/tech", "category": "technology", "enabled": True, "notes": _NBC_TERMS},
    {"name": "NBC News · Pop Culture", "publisher": "NBC News", "url": "https://feeds.nbcnews.com/nbcnews/public/pop-culture", "category": "entertainment", "enabled": True, "notes": _NBC_TERMS},
    {"name": "BBC News · World", "publisher": "BBC News", "url": "https://feeds.bbci.co.uk/news/world/rss.xml", "category": "world", "enabled": False, "notes": _REVIEW},
    {"name": "BBC News · Technology", "publisher": "BBC News", "url": "https://feeds.bbci.co.uk/news/technology/rss.xml", "category": "technology", "enabled": False, "notes": _REVIEW},
    {"name": "BBC Sport", "publisher": "BBC Sport", "url": "https://feeds.bbci.co.uk/sport/rss.xml", "category": "sports", "enabled": False, "notes": _REVIEW},
    {"name": "NPR News", "publisher": "NPR", "url": "https://feeds.npr.org/1001/rss.xml", "category": "top", "enabled": False, "notes": _REVIEW},
    {"name": "Al Jazeera · All News", "publisher": "Al Jazeera", "url": "https://www.aljazeera.com/xml/rss/all.xml", "category": "world", "enabled": False, "notes": _REVIEW},
    {"name": "The Guardian · World", "publisher": "The Guardian", "url": "https://www.theguardian.com/world/rss", "category": "world", "enabled": False, "notes": _REVIEW},
]

DEFAULT_CATEGORIES = [
    ("top", "Top Stories", "The most important headlines right now."),
    ("world", "World", "International news and global affairs."),
    ("politics", "Politics", "Government, elections and policy."),
    ("business", "Business", "Markets, companies and the economy."),
    ("technology", "Technology", "Tech companies, gadgets, AI and the internet."),
    ("science", "Science", "Discoveries, space and the environment."),
    ("health", "Health", "Medicine, wellness and public health."),
    ("entertainment", "Entertainment", "Film, TV, music and culture."),
    ("sports", "Sports", "Scores, teams and athletes."),
]


def default_database_url():
    """Use an ephemeral database on Vercel when no external database is set."""
    if os.getenv("VERCEL"):
        # An in-memory database avoids writes to Vercel's read-only deployment
        # filesystem. Production deployments should provide DATABASE_URL.
        return "sqlite://"
    return "sqlite:///news.db"


def normalize_postgres_url(url):
    """Pin the psycopg 3 driver so the URL works with every SQLAlchemy version.

    SQLAlchemy 2.0 maps plain ``postgresql://`` to psycopg2 while 2.1 maps it to
    psycopg 3; naming the driver avoids depending on whichever is installed.
    """
    for prefix in ("postgres://", "postgresql://", "postgresql+psycopg2://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def database_url():
    """Select a database URL that is safe for the current runtime."""
    configured_url = env_value("DATABASE_URL", "")
    if os.getenv("VERCEL"):
        persistent_enabled = env_value("ENABLE_PERSISTENT_DATABASE", "false").lower() == "true"
        if persistent_enabled and configured_url.startswith(("postgresql://", "postgres://", "postgresql+")):
            return normalize_postgres_url(configured_url)
        return default_database_url()
    return normalize_postgres_url(configured_url or default_database_url())


def engine_options(url):
    if url.startswith("sqlite"):
        # Wait for locks instead of failing immediately when the scheduler and a
        # request write at the same time.
        return {"connect_args": {"timeout": 15}}
    return {"pool_pre_ping": True, "pool_recycle": 280}


class Config:
    SITE_NAME = env_value("SITE_NAME", "Dy News")
    SITE_TAGLINE = env_value("SITE_TAGLINE", "World news, updated around the clock.")
    # Homepage social-share preview (Facebook, Telegram, X…). The cover image is
    # also the fallback og:image for any page without its own picture.
    SOCIAL_TITLE = env_value("SOCIAL_TITLE", "DY News")
    SOCIAL_DESCRIPTION = env_value("SOCIAL_DESCRIPTION", "ព័ត៌មានថ្មីៗ")
    SECRET_KEY = env_value("SECRET_KEY", "dev-only-change-me")
    SQLALCHEMY_DATABASE_URI = database_url()
    SQLALCHEMY_ENGINE_OPTIONS = engine_options(SQLALCHEMY_DATABASE_URI)
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    ADMIN_USERNAME = env_value("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD = env_value("ADMIN_PASSWORD", "")
    ADMIN_PASSWORD_HASH = env_value("ADMIN_PASSWORD_HASH", "")
    LOGIN_MAX_ATTEMPTS = env_int("LOGIN_MAX_ATTEMPTS", 5, 1)
    LOGIN_LOCKOUT_SECONDS = env_int("LOGIN_LOCKOUT_SECONDS", 600, 30)

    # News collection
    APP_TIMEZONE = env_value("APP_TIMEZONE", "Asia/Phnom_Penh")
    RSS_TIMEOUT = env_int("RSS_TIMEOUT", 15, 2, 60)
    RSS_CACHE_SECONDS = env_int("RSS_CACHE_SECONDS", 600, 0)
    FETCH_RETRIES = env_int("FETCH_RETRIES", 2, 0, 5)
    FETCH_RETRY_BACKOFF = float(env_value("FETCH_RETRY_BACKOFF", "1.5"))
    FETCH_USER_AGENT = env_value("FETCH_USER_AGENT", "DyNewsBot/2.0 (+RSS headline reader)")
    SYNC_INTERVAL_MINUTES = env_int("SYNC_INTERVAL_MINUTES", 10, 5, 120)
    AUTO_SYNC_ENABLED = env_bool("AUTO_SYNC_ENABLED", True)
    IMAGE_LOOKUP_LIMIT = env_int("IMAGE_LOOKUP_LIMIT", 6, 0, 50)
    SUMMARY_MAX_CHARS = env_int("SUMMARY_MAX_CHARS", 600, 120, 2000)
    SYNC_LOCK_SECONDS = env_int("SYNC_LOCK_SECONDS", 900, 60)
    LOG_RETENTION_DAYS = env_int("LOG_RETENTION_DAYS", 30, 1)

    # The in-process scheduler runs on long-lived servers (local, Render, VPS).
    # Serverless platforms (Vercel) use the cron endpoint and on-request refresh.
    SCHEDULER_ENABLED = env_bool("SCHEDULER_ENABLED", not IS_VERCEL)
    SYNC_ON_REQUEST = env_bool("SYNC_ON_REQUEST", IS_VERCEL)
    CRON_SECRET = env_value("CRON_SECRET", "")

    # Google AdSense publisher ID (ca-pub-…). Used for the auto-ads script, the
    # site-verification meta tag and /ads.txt. Set it to blank to turn AdSense off.
    ADSENSE_CLIENT = os.getenv("ADSENSE_CLIENT", "ca-pub-5437602044124743").strip()
    # Site-wide popunder / in-page push scripts from the banner network. Off by default:
    # they can show adult or deceptive ads, which risks AdSense approval.
    # Set AD_GLOBAL_SCRIPTS=true in the environment to switch them back on.
    AD_GLOBAL_SCRIPTS = env_bool("AD_GLOBAL_SCRIPTS", False)

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = env_bool("SESSION_COOKIE_SECURE", False)
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    WTF_CSRF_TIME_LIMIT = 8 * 3600
    SEND_FILE_MAX_AGE_DEFAULT = 60 * 60 * 24 * 7
    PUBLIC_CACHE_SECONDS = env_int("PUBLIC_CACHE_SECONDS", 60, 0)
