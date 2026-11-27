"""Tiny in-process TTL cache for expensive, frequently repeated read queries.

Values are cleared whenever articles change (imports, admin edits), so the
cache only smooths out bursts of traffic; it never serves stale data for long.
"""
import threading
import time

_store = {}
_lock = threading.Lock()


def cached(key, ttl, producer):
    now = time.monotonic()
    with _lock:
        hit = _store.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = producer()
    with _lock:
        _store[key] = (now + ttl, value)
    return value


def clear():
    with _lock:
        _store.clear()
