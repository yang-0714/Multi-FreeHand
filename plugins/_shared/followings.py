"""Shared refresh timing and locking for channel following lists."""
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from _shared import platform_compat as fcntl


FOLLOWINGS_TTL_MS = 24 * 60 * 60 * 1000
FOLLOWINGS_RETRY_MS = 60 * 60 * 1000


def _within_window(cache, field, now, interval):
    value = cache.get(field) if cache is not None else None
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= now and now - value < interval


def fresh(cache, now):
    return _within_window(cache, "fetchedAt", now, FOLLOWINGS_TTL_MS)


def refresh_throttled(cache, now):
    return _within_window(cache, "attemptedAt", now, FOLLOWINGS_RETRY_MS)


@contextmanager
def refresh_lock(path: Path) -> Iterator[bool]:
    lock_path = path.with_name(".followings.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
