from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()

from .article import Article, ImportStatus, utcnow  # noqa: E402,F401
from .news import Category, JobLock, NewsSource, Setting, SyncLog, SyncRun  # noqa: E402,F401
