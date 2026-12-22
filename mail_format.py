"""Shared plain-text formatting for error alerts and daily reports."""

import shlex
from datetime import datetime, timedelta, timezone


MAX_BODY_BYTES = 48_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def container_identity(container_id: str, name: str | None) -> str:
    return f"{name[:256]} ({container_id[:256]})" if name else container_id[:256]


def format_group(
    container_id: str, name: str | None, excerpt: str, first_us: int, last_us: int, count: int,
) -> str:
    first = timestamp(first_us)
    last = timestamp(last_us)
    identity = container_identity(container_id, name)
    since = shlex.quote(first)
    until = shlex.quote(last)
    match = shlex.quote(f"CONTAINER_ID_FULL={container_id}")
    command = f"journalctl --system --since={since} --until={until} {match}"
    if len(container_id) == 12:
        command += " + " + shlex.quote(f"CONTAINER_ID={container_id}")
    return (
        f"\nContainer: {identity}\nOccurrences: {count}\nFirst: {first}\nLast: {last}\n"
        f"{excerpt}\n{command}\n"
    )


def timestamp(realtime_us: int) -> str:
    return (_EPOCH + timedelta(microseconds=realtime_us)).strftime("%Y-%m-%d %H:%M:%S.%f UTC")
