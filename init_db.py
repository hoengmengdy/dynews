"""Create tables, apply additive migrations and seed default categories/sources.

Safe to run repeatedly; the app also does this automatically on startup.
"""
from app import create_app

app = create_app(start_scheduler=False)
print(f"{app.config['SITE_NAME']} database is ready: {app.config['SQLALCHEMY_DATABASE_URI'].split('@')[-1]}")
