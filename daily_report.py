"""Build and deliver daily reports for closed host-local journal windows."""

import fcntl
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, time as wall_time, timedelta, timezone, tzinfo
from pathlib import Path
from subprocess import TimeoutExpired
from zoneinfo import ZoneInfo

import mail_delivery
from error_detection import detect_error, redact_cookie_headers
from graph_mail import GraphMailer, MailError, retry_delay_us
from journal_reader import JournalReadError, JournalReader
from mail_format import MAX_BODY_BYTES, container_identity, format_group


_LOG = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_DAY = timedelta(days=1)
_RETENTION = timedelta(days=7)
_REPORT_TIME = wall_time(8)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_report_checkpoint (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    through_us INTEGER,
    retry_at_us INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO daily_report_checkpoint (id) VALUES (1);
CREATE TABLE IF NOT EXISTS daily_report_outbox (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    end_us INTEGER NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
"""
_GROUP_SCHEMA = """
PRAGMA temp_store = FILE;
PRAGMA cache_size = -2048;
CREATE TABLE report_group (
    container_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    container_name TEXT,
    excerpt TEXT NOT NULL,
    first_us INTEGER NOT NULL,
    last_us INTEGER NOT NULL,
    occurrences INTEGER NOT NULL,
    PRIMARY KEY (container_id, fingerprint)
) WITHOUT ROWID;
"""
_RECORD_GROUP = """
INSERT INTO report_group (container_id, fingerprint, container_name, excerpt, first_us, last_us, occurrences)
VALUES (?, ?, ?, ?, ?, ?, 1)
ON CONFLICT (container_id, fingerprint) DO UPDATE SET
    container_name = CASE WHEN excluded.last_us >= last_us
        THEN COALESCE(NULLIF(excluded.container_name, ''), container_name) ELSE container_name END,
    excerpt = CASE WHEN excluded.last_us >= last_us THEN excluded.excerpt ELSE excerpt END,
    first_us = MIN(first_us, excluded.first_us),
    last_us = MAX(last_us, excluded.last_us),
    occurrences = occurrences + 1
"""


class DailyReporter:
    """Persist the reporting checkpoint and at most one pending report."""

    def __init__(self, database: Path, *, zone: tzinfo | None = None):
        self.database = Path(database).resolve()
        self.zone = zone
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(_SCHEMA + mail_delivery.SCHEMA)

    def deliver(
        self, reader: JournalReader, mailer: GraphMailer, *, clock: Callable[[], int] | None = None,
    ) -> bool:
        """Try the oldest due report within retention. Clock units are Unix microseconds."""
        if clock is None:
            clock = _now_us
        lock_path = self.database.with_name(self.database.name + ".report.lock")
        with lock_path.open("ab") as lock, closing(sqlite3.connect(self.database)) as connection:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            now_us = clock()
            cutoff_us = _to_us(_from_us(now_us) - _RETENTION)
            with connection:
                expired = connection.execute(
                    "DELETE FROM daily_report_outbox WHERE end_us <= ?", (cutoff_us,),
                ).rowcount
            if expired:
                _LOG.warning("An undelivered daily report expired from the outbox")

            checkpoint, retry_at = connection.execute(
                "SELECT through_us, retry_at_us FROM daily_report_checkpoint WHERE id = 1",
            ).fetchone()
            if now_us < retry_at:
                return False

            pending = connection.execute(
                "SELECT end_us, subject, body, attempts FROM daily_report_outbox WHERE id = 1",
            ).fetchone()
            if pending is None:
                zone = self.zone if self.zone is not None else _host_zone()
                window = _next_window(now_us, cutoff_us, checkpoint, zone)
                if window is None:
                    return False
                start_us, end_us = window
                skipped_from = checkpoint if checkpoint is not None and checkpoint < start_us else None
                subject, body = _build_report(reader, start_us, end_us, zone, skipped_from)
                with connection:
                    # On the first run, retain the initial boundary even if the
                    # report expires before Graph accepts it.
                    connection.execute(
                        """UPDATE daily_report_checkpoint SET through_us = COALESCE(through_us, ?)
                           WHERE id = 1""", (start_us,),
                    )
                    connection.execute(
                        "INSERT INTO daily_report_outbox (id, end_us, subject, body) VALUES (1, ?, ?, ?)",
                        (end_us, subject, body),
                    )
                pending = end_us, subject, body, 0

            return self._send_pending(connection, mailer, clock, pending)

    def _send_pending(
        self, connection: sqlite3.Connection, mailer: GraphMailer, clock: Callable[[], int],
        pending: tuple[int, str, str, int],
    ) -> bool:
        end_us, subject, body, attempts = pending
        with mail_delivery.send_slot(self.database, wait=True) as ready:
            now_us = clock()
            if not ready or mail_delivery.throttled(connection, now_us):
                return False

            attempts += 1
            with connection:
                connection.execute("UPDATE daily_report_outbox SET attempts = ? WHERE id = 1", (attempts,))
                self._postpone(connection, now_us + retry_delay_us(attempts))

            try:
                mailer.send(subject, redact_cookie_headers(body))
            except MailError as exc:
                delay_us = retry_delay_us(attempts, exc)
                failed_at = clock()
                with connection:
                    self._postpone(connection, failed_at + delay_us)
                    mail_delivery.record_failure(connection, failed_at, exc, delay_us)
                _LOG.warning("Daily report attempt %d failed (%s). Retrying in %.1f seconds.",
                             attempts, exc, delay_us / 1_000_000)
                return False

            with connection:
                connection.execute(
                    "UPDATE daily_report_checkpoint SET through_us = ?, retry_at_us = 0 WHERE id = 1",
                    (end_us,),
                )
                connection.execute("DELETE FROM daily_report_outbox WHERE id = 1")
            return True

    @staticmethod
    def _postpone(connection: sqlite3.Connection, until_us: int) -> None:
        connection.execute("UPDATE daily_report_checkpoint SET retry_at_us = ? WHERE id = 1", (until_us,))


def _next_window(
    now_us: int, cutoff_us: int, checkpoint: int | None, zone: tzinfo,
) -> tuple[int, int] | None:
    latest_day = _latest_boundary_day(now_us, zone)
    if checkpoint is None:
        return _boundary_us(latest_day - _DAY, zone), _boundary_us(latest_day, zone)

    oldest_day = _latest_boundary_day(cutoff_us, zone)
    start_us = max(checkpoint, _boundary_us(oldest_day, zone))
    end_day = _from_us(start_us).astimezone(zone).date()
    if _boundary_us(end_day, zone) <= start_us:
        end_day += _DAY
    if end_day > latest_day:
        return None
    return start_us, _boundary_us(end_day, zone)


def _latest_boundary_day(instant_us: int, zone: tzinfo) -> date:
    day = _from_us(instant_us).astimezone(zone).date()
    return day if _boundary_us(day, zone) <= instant_us else day - _DAY


def _boundary_us(day: date, zone: tzinfo) -> int:
    return _to_us(datetime.combine(day, _REPORT_TIME, zone))


def _to_us(instant: datetime) -> int:
    return (instant - _EPOCH) // timedelta(microseconds=1)


def _from_us(instant_us: int) -> datetime:
    return _EPOCH + timedelta(microseconds=instant_us)


def _now_us() -> int:
    return time.time_ns() // 1_000


def _host_zone() -> ZoneInfo:
    with open("/etc/localtime", "rb") as zone_file:
        return ZoneInfo.from_file(zone_file)


def _scan_groups(
    groups: sqlite3.Connection, reader: JournalReader, start_us: int, end_us: int,
) -> list[str]:
    gaps = []
    try:
        for batch in reader.read_window(start_us, end_us):
            if batch.gap:
                gaps.append(batch.gap)
            for entry in batch.entries:
                error = detect_error(entry)
                if error is None:
                    continue
                groups.execute(
                    _RECORD_GROUP,
                    (entry.container_id, error.fingerprint, entry.container_name, error.excerpt,
                     entry.realtime_us, entry.realtime_us),
                )
    except (JournalReadError, TimeoutExpired, OSError):
        gaps.append("Reading the system journal failed before the window could be fully checked.")
        _LOG.warning("Daily report journal scan did not complete for window ending %s", _from_us(end_us))
    return gaps


def _build_report(
    reader: JournalReader, start_us: int, end_us: int, zone: tzinfo, skipped_from: int | None,
) -> tuple[str, str]:
    start = _from_us(start_us).astimezone(zone)
    end = _from_us(end_us).astimezone(zone)
    subject = f"Journal Watchdog daily report for {end:%Y-%m-%d}"
    header = f"Window: {start:%Y-%m-%d %H:%M %z} to {end:%Y-%m-%d %H:%M %z} (end excluded).\n"
    if skipped_from is not None:
        skipped_start = _from_us(skipped_from).astimezone(zone)
        header += (
            f"Catch-up limit: reporting windows between {skipped_start:%Y-%m-%d %H:%M %z} "
            f"and {start:%Y-%m-%d %H:%M %z} expired.\n"
        )
        _LOG.warning("Skipped daily report windows beyond the catch-up limit (%s to %s)", skipped_start, start)
    # SQLite's empty filename creates a private temporary database that spills
    # to disk past its page cache and is removed when the connection closes.
    with closing(sqlite3.connect("")) as groups:
        groups.executescript(_GROUP_SCHEMA)
        with groups:
            gaps = _scan_groups(groups, reader, start_us, end_us)
        if gaps:
            subject += " (incomplete journal)"
            header += "Incomplete journal coverage. " + " ".join(dict.fromkeys(gaps)) + "\n"
        budget = MAX_BODY_BYTES - len(header.encode("utf-8"))
        return subject, header + _format_counts(groups, budget, incomplete=bool(gaps))


def _format_counts(groups: sqlite3.Connection, budget: int, *, incomplete: bool) -> str:
    total, group_count, container_count = groups.execute(
        "SELECT SUM(occurrences), COUNT(*), COUNT(DISTINCT container_id) FROM report_group",
    ).fetchone()
    if not group_count:
        if incomplete:
            return "No errors were observed in the available records. The total is unknown.\n"
        return "No errors detected.\n"

    lines = [
        f"Observed {total} error occurrence(s) in {group_count} group(s) across {container_count} container(s).\n",
        "\nErrors by container\n",
    ]
    remaining = budget // 4 - 256  # Leave most of the email available for group excerpts.
    omitted_containers = omitted_total = 0
    containers = groups.execute(
        """SELECT container_id, SUM(occurrences) AS total FROM report_group
           GROUP BY container_id ORDER BY total DESC, container_id""",
    )
    for container_id, count in containers:
        name_row = groups.execute(
            """SELECT container_name FROM report_group
               WHERE container_id = ? AND container_name <> ''
               ORDER BY last_us DESC, fingerprint LIMIT 1""", (container_id,),
        ).fetchone()
        name = name_row[0] if name_row else None
        line = f"{container_identity(container_id, name)}: {count}\n"
        size = len(line.encode("utf-8"))
        if size <= remaining:
            lines.append(line)
            remaining -= size
        else:
            omitted_containers += 1
            omitted_total += count
    if omitted_containers:
        lines.append(f"Omitted container counts: {omitted_containers} container(s), {omitted_total} occurrence(s).\n")
    lines.append("\nError groups\n")

    remaining = budget - sum(len(line.encode("utf-8")) for line in lines) - 128
    omitted_groups = omitted_total = 0
    # Sort metadata, keeping excerpts in the table until they might fit.
    ordered_groups = groups.execute(
        """SELECT container_id, fingerprint, container_name, first_us, last_us,
                  occurrences, LENGTH(CAST(excerpt AS BLOB))
           FROM report_group ORDER BY occurrences DESC, container_id, fingerprint""",
    )
    for container_id, fingerprint, name, first_us, last_us, count, excerpt_size in ordered_groups:
        if excerpt_size <= remaining:
            excerpt, = groups.execute(
                "SELECT excerpt FROM report_group WHERE container_id = ? AND fingerprint = ?",
                (container_id, fingerprint),
            ).fetchone()
            block = format_group(container_id, name, excerpt, first_us, last_us, count)
            size = len(block.encode("utf-8"))
            if size <= remaining:
                lines.append(block)
                remaining -= size
                continue
        omitted_groups += 1
        omitted_total += count
    if omitted_groups:
        lines.append(f"\nOmitted group details: {omitted_groups} group(s), {omitted_total} occurrence(s).\n")
    return "".join(lines)
