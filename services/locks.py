"""Database lease locks.

Every gunicorn worker, scheduler thread, cron request and CLI run shares the
same database, so a row in ``job_locks`` guarantees that only one news
synchronization runs at a time across all of them. Leases expire, so a crashed
worker can never block synchronization permanently.
"""
import os
import socket
import uuid
from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from models import JobLock, db, utcnow


def _owner_id():
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def acquire_lock(name, ttl_seconds):
    """Return an owner token if the lock was acquired, otherwise ``None``."""
    now = utcnow()
    owner = _owner_id()
    expires = now + timedelta(seconds=ttl_seconds)
    try:
        db.session.add(JobLock(name=name, owner=owner, acquired_at=now, expires_at=expires))
        db.session.commit()
        return owner
    except IntegrityError:
        db.session.rollback()
    result = db.session.execute(
        update(JobLock)
        .where(JobLock.name == name, JobLock.expires_at < now)
        .values(owner=owner, acquired_at=now, expires_at=expires)
    )
    db.session.commit()
    return owner if result.rowcount == 1 else None


def extend_lock(name, owner, ttl_seconds):
    db.session.execute(
        update(JobLock).where(JobLock.name == name, JobLock.owner == owner)
        .values(expires_at=utcnow() + timedelta(seconds=ttl_seconds))
    )
    db.session.commit()


def release_lock(name, owner):
    db.session.rollback()
    db.session.execute(
        update(JobLock).where(JobLock.name == name, JobLock.owner == owner)
        .values(owner=None, expires_at=utcnow() - timedelta(seconds=1))
    )
    db.session.commit()


def lock_holder(name):
    row = db.session.get(JobLock, name)
    if row and row.owner and row.expires_at > utcnow():
        return row
    return None
