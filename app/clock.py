"""Strictly increasing UTC clock.

Windows' system clock can tick as coarsely as ~15 ms, so two consecutive ``datetime.now()`` calls
may return the *same* instant. Recovery verification requires every counted sample to come from a
strictly newer scrape, so equal timestamps made verification escalate spuriously on such hosts.
``strict_utc_now`` guarantees each call returns a later instant than the previous one.
"""

from datetime import UTC, datetime, timedelta
from threading import Lock

_lock = Lock()
_last: datetime | None = None


def strict_utc_now() -> datetime:
    """Return the current UTC time, never equal to or earlier than a previous return value."""
    global _last
    with _lock:
        now = datetime.now(UTC)
        if _last is not None and now <= _last:
            now = _last + timedelta(microseconds=1)
        _last = now
        return now
