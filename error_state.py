"""Aggregate Docker application errors and checkpoint journal batches in SQLite."""

import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import alert_state
import mail_delivery
from error_detection import DetectedError, detect_error, redact_cookie_headers
from graph_mail import GraphMailer, MailError, retry_delay_us
from journal_reader import CursorStore, JournalBatch, JournalEntry, JournalReader


_RETENTION_US = 7 * 24 * 60 * 60 * 1_000_000
_LOG = logging.getLogger(__name__)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS error_group (
    id INTEGER PRIMARY KEY,
    container_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    container_name TEXT,
    excerpt TEXT NOT NULL,
    excerpt_realtime_us INTEGER NOT NULL,
    UNIQUE (container_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS error_occurrence (
    cursor TEXT PRIMARY KEY NOT NULL,
    group_id INTEGER NOT NULL REFERENCES error_group(id),
    realtime_us INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS error_occurrence_by_time ON error_occurrence (realtime_us);
CREATE INDEX IF NOT EXISTS error_occurrence_by_group ON error_occurrence (group_id);
"""


@dataclass(frozen=True)
class ErrorGroup:
    container_id: str
    fingerprint: str
    container_name: str | None
    excerpt: str
    first_realtime_us: int
    last_realtime_us: int
    count: int


class ErrorState:
    """Keep seven days of error occurrences in a persistent SQLite database."""

    def __init__(self, database: Path):
        self.database = Path(database).resolve()
        with closing(self._connect()) as connection, connection:
            connection.executescript(_SCHEMA + alert_state.SCHEMA + mail_delivery.SCHEMA)
            CursorStore(connection)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def poll(self, reader: JournalReader, *, now_us: int | None = None) -> JournalBatch:
        """Read a batch, commit its cursor and errors together, and return its gap status."""
        with closing(self._connect()) as connection:
            with connection:
                cursor_store = CursorStore(connection)
                previous = cursor_store.load()
            # Reading the journal can block. Release the SQLite write lock first.
            batch = reader.read(previous)
            now_us = time.time_ns() // 1_000 if now_us is None else now_us
            cutoff = now_us - _RETENTION_US

            with connection:
                # The comparison also rejects stale concurrent batches.
                cursor_store.save(previous, batch.cursor)
                for entry in batch.entries:
                    if entry.realtime_us >= cutoff:
                        error = detect_error(entry)
                        if error is not None:
                            self._record(connection, entry, error)
                self._prune(connection, cutoff)
        return batch

    def deliver_alerts(self, mailer: GraphMailer, *, clock: Callable[[], int] | None = None) -> bool:
        """Try one pending error email. The clock returns Unix microseconds."""
        if clock is None:
            clock = _now_us
        # Send outside a SQLite write transaction while excluding other senders.
        with mail_delivery.send_slot(self.database) as ready, closing(self._connect()) as connection:
            if not ready:
                return False
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                now_us = clock()
                self._prune(connection, now_us - _RETENTION_US)
                pending = alert_state.prepare(connection, now_us, _RETENTION_US)
            if pending is None:
                return False

            subject, body, attempts = pending
            try:
                mailer.send(subject, redact_cookie_headers(body))
            except MailError as exc:
                delay_us = retry_delay_us(attempts, exc)
                failed_at = clock()
                with connection:
                    alert_state.postpone(connection, failed_at + delay_us)
                    mail_delivery.record_failure(connection, failed_at, exc, delay_us)
                _LOG.warning("Error email attempt %d failed (%s). Retrying in %.1f seconds.",
                             attempts, exc, delay_us / 1_000_000)
                return False
            with connection:
                alert_state.accepted(connection, clock())
            return True

    def groups(self) -> list[ErrorGroup]:
        """Return counts and time ranges for the retained error occurrences."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT g.container_id, g.fingerprint, g.container_name, g.excerpt,
                          MIN(o.realtime_us), MAX(o.realtime_us), COUNT(*)
                   FROM error_occurrence AS o
                   JOIN error_group AS g ON g.id = o.group_id
                   GROUP BY g.id
                   ORDER BY MAX(o.realtime_us) DESC, g.container_id, g.fingerprint"""
            )
            return [ErrorGroup(*row) for row in rows]

    @staticmethod
    def _record(connection: sqlite3.Connection, entry: JournalEntry, error: DetectedError) -> None:
        # Recovery can scan already-processed journal records.
        if connection.execute(
            "SELECT 1 FROM error_occurrence WHERE cursor = ?", (entry.cursor,)
        ).fetchone():
            return

        group_id, = connection.execute(
            """INSERT INTO error_group
                   (container_id, fingerprint, container_name, excerpt, excerpt_realtime_us)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (container_id, fingerprint) DO UPDATE SET
                   container_name = CASE
                       WHEN excluded.excerpt_realtime_us >= excerpt_realtime_us
                           THEN COALESCE(excluded.container_name, container_name)
                       ELSE container_name END,
                   excerpt = CASE WHEN excluded.excerpt_realtime_us >= excerpt_realtime_us
                       THEN excluded.excerpt ELSE excerpt END,
                   excerpt_realtime_us = MAX(excluded.excerpt_realtime_us, excerpt_realtime_us)
               RETURNING id""",
            (entry.container_id, error.fingerprint, entry.container_name, error.excerpt, entry.realtime_us),
        ).fetchone()
        connection.execute(
            "INSERT INTO error_occurrence (cursor, group_id, realtime_us) VALUES (?, ?, ?)",
            (entry.cursor, group_id, entry.realtime_us),
        )
        alert_state.record(connection, group_id, entry.cursor, entry.realtime_us, error.excerpt)

    @staticmethod
    def _prune(connection: sqlite3.Connection, cutoff: int) -> None:
        expired = alert_state.count_expiring(connection, cutoff)
        if expired:
            _LOG.warning("%d unbatched error occurrence(s) expired before notification", expired)
        deleted = connection.execute("DELETE FROM error_occurrence WHERE realtime_us < ?", (cutoff,))
        if deleted.rowcount:
            connection.execute(
                """DELETE FROM error_group
                   WHERE NOT EXISTS (SELECT 1 FROM error_occurrence WHERE group_id = error_group.id)"""
            )
        alert_state.prune_episodes(connection, cutoff)


def _now_us() -> int:
    return time.time_ns() // 1_000
