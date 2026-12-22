"""Poll journald, deduplicate alerts, and send best-effort daily reports."""

import fnmatch
import hashlib
import logging
import os
import signal
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, time as wall_time, timedelta
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event

from error_detection import detect_error
from graph_mail import GraphMailer, MailError
from journal_reader import JournalReadError, JournalReader
from mail_format import MAX_BODY_BYTES, format_group

LOG = logging.getLogger(__name__)
SECOND = 1_000_000
MINUTE = 60 * SECOND
DAY = 24 * 60 * MINUTE
POLL_SECONDS = 300
COOLDOWNS = (15 * MINUTE, 60 * MINUTE, 360 * MINUTE)
MAX_GROUPS = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoint (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fingerprint (
    hash TEXT PRIMARY KEY, last_seen INTEGER NOT NULL,
    last_attempt INTEGER NOT NULL, attempts INTEGER NOT NULL
);
"""


@dataclass
class Group:
    container_id: str
    name: str | None
    excerpt: str
    first: int
    last: int
    count: int = 1

    def add(self, entry):
        self.first = min(self.first, entry.realtime_us)
        self.last = max(self.last, entry.realtime_us)
        self.count += 1


def ignored(entry, patterns):
    return any(fnmatch.fnmatchcase(value, pattern)
               for pattern in patterns
               for value in (entry.container_id, (entry.container_name or "").lstrip("/")))


def scan(reader, start, end, patterns):
    """Aggregate a journal window in memory; never copy log lines to SQLite."""
    groups = {}
    total = 0
    omitted = 0
    by_container = {}
    gaps = set()
    for batch in reader.read_window(start, end):
        if batch.gap:
            gaps.add(batch.gap)
        for entry in batch.entries:
            if ignored(entry, patterns):
                continue
            error = detect_error(entry)
            if error is None:
                continue
            total += 1
            identity = entry.container_name or entry.container_id
            by_container[identity] = by_container.get(identity, 0) + 1
            key = hashlib.sha256(f"{entry.container_id}\0{error.fingerprint}".encode()).hexdigest()
            if key in groups:
                groups[key].add(entry)
            elif len(groups) < MAX_GROUPS:
                groups[key] = Group(entry.container_id, entry.container_name, error.excerpt,
                                    entry.realtime_us, entry.realtime_us)
            else:
                omitted += 1
    return groups, total, omitted, gaps, by_container


def checkpoint(db, key, default=0):
    row = db.execute("SELECT value FROM checkpoint WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def save(db, key, value):
    db.execute("INSERT OR REPLACE INTO checkpoint VALUES (?, ?)", (key, value))


def eligible(db, groups, now):
    """Remember only a hash and cooldown metadata per error, not occurrences."""
    alerts = []
    for key, group in groups.items():
        row = db.execute(
            "SELECT last_seen, last_attempt, attempts FROM fingerprint WHERE hash = ?", (key,)
        ).fetchone()
        last_seen, last_attempt, attempts = row or (0, 0, 0)
        if row is None or group.first - last_seen >= DAY:
            attempts = 0
        if attempts == 0 or (attempts <= len(COOLDOWNS) and
                             now - last_attempt >= COOLDOWNS[attempts - 1]):
            alerts.append(group)
            last_attempt, attempts = now, attempts + 1
        db.execute("INSERT OR REPLACE INTO fingerprint VALUES (?, ?, ?, ?)",
                   (key, max(last_seen, group.last), last_attempt, attempts))
    db.execute("DELETE FROM fingerprint WHERE last_seen < ?", (now - 7 * DAY,))
    return alerts


def format_message(groups, total, omitted, gaps=(), by_container=None):
    lines = [f"Detected error occurrences: {total}.\n"]
    if gaps:
        lines.append("Incomplete journal coverage: " + "; ".join(sorted(gaps)) + "\n")
    if by_container:
        lines.append("Errors by container:\n")
        for name, count in sorted(by_container.items()):
            line = f"{name[:256]}: {count}\n"
            if sum(len(item.encode()) for item in lines) + len(line.encode()) > 8000:
                lines.append("Further container counts omitted.\n")
                break
            lines.append(line)
    remaining = MAX_BODY_BYTES - sum(len(line.encode()) for line in lines) - 200
    for group in groups:
        block = format_group(group.container_id, group.name, group.excerpt,
                             group.first, group.last, group.count)
        size = len(block.encode())
        if size <= remaining:
            lines.append(block)
            remaining -= size
        else:
            omitted += group.count
    if omitted:
        lines.append(f"\nError occurrences without individual details: {omitted}. See journald.\n")
    return "".join(lines)


def send_once(mailer, subject, body):
    try:
        mailer.send(subject, body)
    except MailError as exc:
        LOG.warning("Email failed (not retried): %s", exc)


def poll(db, reader, mailer, patterns, now):
    start = checkpoint(db, "poll", now - POLL_SECONDS * SECOND)
    if now - start < POLL_SECONDS * SECOND:
        return
    groups, _, omitted, gaps, _ = scan(reader, start, now, patterns)
    for gap in gaps:
        LOG.warning("%s", gap)
    with db:
        alerts = eligible(db, groups, now)
        save(db, "poll", now)
    # Checkpoint before sending: no durable queue and no retry on mail failure.
    if alerts or omitted:
        count = sum(group.count for group in alerts) + omitted
        send_once(mailer, f"Journal Watchdog: {count} error occurrence(s)",
                  format_message(alerts, count, omitted))


def daily_window(now):
    current = datetime.fromtimestamp(now / SECOND)
    day = current.date()
    if current.time() < wall_time(8):
        day -= timedelta(days=1)
    start = datetime.combine(day - timedelta(days=1), wall_time(8))
    end = datetime.combine(day, wall_time(8))
    return int(start.timestamp() * SECOND), int(end.timestamp() * SECOND)


def report(db, reader, mailer, patterns, now):
    start, end = daily_window(now)
    if checkpoint(db, "report") >= end:
        return
    groups, total, omitted, gaps, by_container = scan(reader, start, end, patterns)
    with db:
        save(db, "report", end)
    day = datetime.fromtimestamp(end / SECOND).date()
    send_once(mailer, f"Journal Watchdog daily report — {day}",
              format_message(groups.values(), total, omitted, gaps, by_container))


def run(state_dir, stop):
    mailer = GraphMailer.from_env()
    patterns = tuple(part.strip() for part in os.environ.get("IGNORE_CONTAINERS", "").split(",")
                     if part.strip())
    os.environ.pop("GRAPH_CLIENT_SECRET", None)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    reader = JournalReader()
    with closing(sqlite3.connect(state_dir / "watchdog.sqlite")) as db:
        db.executescript(SCHEMA)
        now = time.time_ns() // 1000
        # A fresh start or long downtime must not replay old alerts.
        with db:
            save(db, "poll", max(checkpoint(db, "poll"), now - POLL_SECONDS * SECOND))
        while not stop.is_set():
            started = time.monotonic()
            now = time.time_ns() // 1000
            for task in (poll, report):
                try:
                    task(db, reader, mailer, patterns, now)
                except (JournalReadError, TimeoutExpired, OSError, sqlite3.Error) as exc:
                    LOG.warning("%s failed: %s", task.__name__, exc)
            stop.wait(max(0, POLL_SECONDS - (time.monotonic() - started)))


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        run(Path(os.environ.get("STATE_DIRECTORY", "/var/lib/journal-watchdog")), stop)
    except (ValueError, OSError, sqlite3.Error) as exc:
        LOG.error("%s", exc)
        return os.EX_CONFIG if isinstance(exc, ValueError) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
