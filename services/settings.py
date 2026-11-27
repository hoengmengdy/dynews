"""Typed runtime settings stored in the ``settings`` table (editable in the admin)."""
from flask import current_app

from models import Setting, db

MIN_INTERVAL, MAX_INTERVAL = 5, 120


def _defaults():
    cfg = current_app.config
    return {
        "auto_sync_enabled": bool(cfg.get("AUTO_SYNC_ENABLED", True)),
        "sync_interval_minutes": int(cfg.get("SYNC_INTERVAL_MINUTES", 10)),
        "image_lookup_enabled": int(cfg.get("IMAGE_LOOKUP_LIMIT", 6)) > 0,
    }


def _coerce(key, raw, default):
    if raw is None:
        return default
    if isinstance(default, bool):
        return str(raw).lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        if key == "sync_interval_minutes":
            value = max(MIN_INTERVAL, min(MAX_INTERVAL, value))
        return value
    return raw


def get_setting(key):
    defaults = _defaults()
    row = db.session.get(Setting, key)
    return _coerce(key, row.value if row else None, defaults.get(key))


def all_settings():
    defaults = _defaults()
    stored = {row.key: row.value for row in Setting.query.all()}
    return {key: _coerce(key, stored.get(key), default) for key, default in defaults.items()}


def set_setting(key, value):
    row = db.session.get(Setting, key) or Setting(key=key)
    row.value = str(value).lower() if isinstance(value, bool) else str(value)
    db.session.add(row)
    db.session.commit()
