"""Opt-in STAR-HERD observation-time filtering and bounded pagination.

Filtering is by persisted Node 2 `observed_at` (UTC). This can be Node 1
inference time, NOT EXIF image capture time when the camera UTC offset is
unverified. Existing queries without the extension behave exactly as before.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone

EXTENSION_KEY = 'starherd_time_range'
MAX_PAGE_SIZE = 5
MAX_OFFSET = 100000


def _utc(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('timestamps must be nonempty ISO-8601 strings with a UTC offset')
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError('invalid ISO-8601 timestamp') from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError('timestamps must have an explicit timezone offset')
    return stamp.astimezone(timezone.utc)


@dataclass(frozen=True)
class TimeWindow:
    from_at: datetime | None
    until_at: datetime | None
    offset: int
    limit: int

    def contains(self, timestamp: str) -> bool:
        try:
            observed = _utc(timestamp)
        except ValueError:
            return False
        return ((self.from_at is None or observed >= self.from_at) and
                (self.until_at is None or observed < self.until_at))

    def describe(self) -> dict:
        def fmt(value):
            return value.isoformat().replace('+00:00', 'Z') if value else None
        return {'basis': 'observed_at', 'from_at': fmt(self.from_at),
                'until_at': fmt(self.until_at)}


def parse_time_window(query: dict) -> TimeWindow | None:
    extension = query.get('extensions', {}).get(EXTENSION_KEY)
    if extension is None:
        return None
    if not isinstance(extension, dict):
        raise ValueError('time-range extension must be an object')
    allowed = {'basis', 'from_at', 'until_at', 'offset', 'limit'}
    if set(extension) - allowed:
        raise ValueError('unrecognized time-range field')
    if extension.get('basis') != 'observed_at':
        raise ValueError('time basis must be observed_at (stored UTC observation time)')
    first, last = extension.get('from_at'), extension.get('until_at')
    if (first is None) != (last is None):
        raise ValueError('from_at and until_at must be supplied together')
    start = _utc(first) if first is not None else None
    end = _utc(last) if last is not None else None
    if start is not None and start >= end:
        raise ValueError('from_at must precede until_at')
    offset = extension.get('offset', 0)
    limit = extension.get('limit', MAX_PAGE_SIZE)
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= MAX_OFFSET:
        raise ValueError('offset must be an integer from 0 to 100000')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError('limit must be an integer from 1 to 5')
    return TimeWindow(start, end, offset, limit)


def utc_sort_key(value: str) -> float:
    """Compare offset-aware ISO timestamps by instant, not their string form."""
    try:
        return _utc(value).timestamp()
    except ValueError:
        return float('-inf')
