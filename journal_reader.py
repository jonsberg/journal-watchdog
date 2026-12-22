"""Read Docker's host journal in forward batches on Ubuntu 24.04 or newer."""

import json
import os
import sqlite3
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field


_SEVERITY_FIELDS = ("LEVEL", "LOG_LEVEL", "SEVERITY", "SEVERITY_TEXT", "SEVERITY_NUMBER")
_JOURNAL_FIELDS = (
    "MESSAGE",
    "CONTAINER_ID_FULL",
    "CONTAINER_ID",
    "CONTAINER_NAME",
    "CONTAINER_PARTIAL_MESSAGE",
    "CONTAINER_PARTIAL_ID",
    "CONTAINER_PARTIAL_ORDINAL",
    "CONTAINER_PARTIAL_LAST",
    "_SYSTEMD_UNIT",
) + _SEVERITY_FIELDS


class JournalReadError(RuntimeError):
    """The journal could not be read reliably."""


class _InvalidCursor(JournalReadError):
    pass


@dataclass(frozen=True)
class JournalEntry:
    cursor: str
    realtime_us: int
    container_id: str
    container_name: str | None
    message: str
    # Docker can split large lines across records. Retain its fragment markers
    # and keep the original message, including any embedded newlines.
    partial_message: bool
    partial_id: str | None
    partial_ordinal: int | None
    partial_last: bool
    severity_fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class JournalBatch:
    entries: tuple[JournalEntry, ...]
    cursor: str | None
    # A recovery batch can replay entries that were already processed.
    gap: str | None = None
    has_more: bool = False


class JournalReader:
    def __init__(self, batch_size: int = 500, unit: str = "journal-watchdog.service"):
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self.batch_size = batch_size
        self.unit = unit

    def read(self, cursor: str | None = None) -> JournalBatch:
        """Read the oldest retained entries or resume after a verified cursor.

        The limit counts scanned journal records, including non-Docker entries.
        Save the returned cursor only after handling the entries and any gap.
        """
        gap = None
        if cursor is None:
            rows = self._read_rows(self.batch_size)
        else:
            try:
                # An inclusive seek lets us check the anchor. Journalctl may
                # silently seek to a nearby entry when the anchor was rotated out.
                rows = self._read_rows(self.batch_size + 1, cursor)
            except _InvalidCursor:
                rows = []
                gap = "Journal rejected the saved cursor. Resuming at the oldest retained entry."

            if rows and rows[0]["__CURSOR"] == cursor:
                rows = rows[1:]
            else:
                if gap is None:
                    gap = "Saved journal cursor is no longer available. Resuming at the oldest retained entry."
                rows = self._read_rows(self.batch_size)
                cursor = None

        # Advance even when every scanned record was skipped by the filter.
        return JournalBatch(
            self._container_entries(rows),
            rows[-1]["__CURSOR"] if rows else cursor,
            gap,
            has_more=len(rows) == self.batch_size,
        )

    def read_window(self, start_us: int, end_us: int) -> Iterator[JournalBatch]:
        """Scan [start_us, end_us) without changing the live reader checkpoint."""
        if end_us <= start_us:
            raise ValueError("The journal window must have a positive duration")
        # journalctl's --until is inclusive and the journal has microsecond precision.
        until = f"--until={_epoch_argument(end_us - 1)}"
        rows = self._read_rows(
            self.batch_size, bounds=(f"--since={_epoch_argument(start_us)}", until),
        )
        if not rows:
            yield JournalBatch((), None, "No system journal records were available in this window.")
            return
        oldest = self._read_rows(1)
        gap = None
        if not oldest or _realtime_us(oldest[0]) > start_us:
            gap = "The oldest retained system journal record is newer than the start of the window."

        while rows:
            anchor = rows[-1]["__CURSOR"]
            in_window = []
            reached_end = False
            for row in rows:
                seen_us = _realtime_us(row)
                if seen_us >= end_us:
                    reached_end = True
                    break
                if seen_us >= start_us:
                    in_window.append(row)
            yield JournalBatch(self._container_entries(in_window), anchor, gap)
            if reached_end or len(rows) < self.batch_size:
                return
            try:
                # journalctl rejects combining --cursor and --since. Some
                # versions also ignore --until when resuming a limited read.
                rows = self._read_rows(self.batch_size + 1, anchor, bounds=(until,))
            except _InvalidCursor:
                rows = []
            if not rows or rows[0]["__CURSOR"] != anchor:
                yield JournalBatch((), anchor, "The journal cursor was lost while scanning this window.")
                return
            rows = rows[1:]
            gap = None

    def _container_entries(self, rows: list[dict]) -> tuple[JournalEntry, ...]:
        entries = []
        for row in rows:
            if row.get("_SYSTEMD_UNIT") == self.unit:
                continue
            container_id = row.get("CONTAINER_ID_FULL") or row.get("CONTAINER_ID")
            if isinstance(container_id, str) and container_id:
                entries.append(_container_entry(row, container_id))

        return tuple(entries)

    def _read_rows(
        self, limit: int, cursor: str | None = None, *, bounds: tuple[str, ...] = (),
    ) -> list[dict]:
        command = [
            "journalctl",
            "--system",
            "--no-pager",
            "--output=json",
            "--all",
            f"--output-fields={','.join(_JOURNAL_FIELDS)}",
            f"--lines=+{limit}",
            *bounds,
        ]
        if cursor is not None:
            command.append(f"--cursor={cursor}")
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "LC_ALL": "C"},
            timeout=30,
        )
        error = result.stderr.strip()
        if result.returncode:
            if cursor is not None and error == "Failed to seek to cursor: Invalid argument":
                raise _InvalidCursor(error)
            raise JournalReadError(error or f"journalctl exited with status {result.returncode}")
        if error:
            # Warnings can signal an incomplete read, even on a zero exit status.
            raise JournalReadError(error)

        rows = []
        # JSON output uses LF separators. str.splitlines would also split on
        # Unicode line separators that can appear inside a JSON string.
        for line in result.stdout.split("\n"):
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise JournalReadError("Invalid JSON in journalctl output") from exc
            row_cursor = row.get("__CURSOR") if isinstance(row, dict) else None
            if not isinstance(row_cursor, str) or not row_cursor:
                raise JournalReadError("Missing cursor in journalctl output")
            rows.append(row)
        return rows


def _epoch_argument(realtime_us: int) -> str:
    seconds, micros = divmod(abs(realtime_us), 1_000_000)
    return f"@{'-' if realtime_us < 0 else ''}{seconds}.{micros:06d}"


def _realtime_us(row: dict) -> int:
    try:
        return int(row["__REALTIME_TIMESTAMP"])
    except (KeyError, TypeError, ValueError) as exc:
        raise JournalReadError("Invalid timestamp in journalctl output") from exc


def _container_entry(row: dict, container_id: str) -> JournalEntry:
    try:
        ordinal = row.get("CONTAINER_PARTIAL_ORDINAL")
        return JournalEntry(
            cursor=row["__CURSOR"],
            realtime_us=_realtime_us(row),
            container_id=container_id,
            container_name=row.get("CONTAINER_NAME"),
            message=_message_text(row["MESSAGE"]),
            partial_message=row.get("CONTAINER_PARTIAL_MESSAGE") == "true",
            partial_id=row.get("CONTAINER_PARTIAL_ID"),
            partial_ordinal=int(ordinal) if ordinal is not None else None,
            partial_last=row.get("CONTAINER_PARTIAL_LAST") == "true",
            severity_fields={
                key: row[key] for key in _SEVERITY_FIELDS if isinstance(row.get(key), str)
            },
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise JournalReadError("Invalid Docker log entry in journalctl output") from exc


def _message_text(value: str | list) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if value and isinstance(value[0], int):
            return bytes(value).decode("utf-8", errors="replace")
        # Journal fields can occur more than once in a single entry.
        return "\n".join(_message_text(item) for item in value)
    raise ValueError("Unexpected MESSAGE type")


class CursorStore:
    """Persist the reader checkpoint in the caller's SQLite transaction."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        connection.execute(
            """CREATE TABLE IF NOT EXISTS journal_cursor (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cursor TEXT
            )"""
        )
        connection.execute("INSERT OR IGNORE INTO journal_cursor (id) VALUES (1)")

    def load(self) -> str | None:
        return self.connection.execute("SELECT cursor FROM journal_cursor WHERE id = 1").fetchone()[0]

    def save(self, previous: str | None, cursor: str | None) -> None:
        updated = self.connection.execute(
            "UPDATE journal_cursor SET cursor = ? WHERE id = 1 AND cursor IS ?",
            (cursor, previous),
        )
        if updated.rowcount != 1:
            raise RuntimeError("The journal cursor changed while reading the batch")
