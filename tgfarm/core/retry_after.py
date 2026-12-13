"""Bounded Retry-After parsing shared by provider transports."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import ceil


def retry_after_seconds_from_headers(
    headers, *, now: datetime | None = None, max_seconds: int = 86_400
) -> int | None:
    """Return whole seconds from delta-seconds or HTTP-date, or None.

    An invalid or unrepresentable date cannot supply a provider deadline.
    Callers retain their own safe retry fallback when this returns None.
    """
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None

    value = str(raw).strip()
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            current = now or datetime.now(UTC)
            if current.tzinfo is None:
                current = current.replace(tzinfo=UTC)
            seconds = ceil(
                (retry_at.astimezone(UTC) - current.astimezone(UTC)).total_seconds()
            )
        except (TypeError, ValueError, OverflowError):
            return None

    return min(max(0, seconds), max(0, int(max_seconds)))
