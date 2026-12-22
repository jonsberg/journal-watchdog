"""SQLite outbox and cooldown state for immediate error notifications."""

import logging
import sqlite3

from graph_mail import retry_delay_us
from mail_delivery import throttled
from mail_format import MAX_BODY_BYTES, format_group


_LOG = logging.getLogger(__name__)
_SECOND_US = 1_000_000
_INACTIVITY_US = 24 * 60 * 60 * _SECOND_US
_COOLDOWNS_US = tuple(minutes * 60 * _SECOND_US for minutes in (0, 15, 60, 360))
_GLOBAL_INTERVAL_US = 5 * 60 * _SECOND_US

SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_episode (
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES error_group(id) ON DELETE CASCADE,
    last_seen_us INTEGER NOT NULL,
    excerpt TEXT NOT NULL,
    sent_count INTEGER NOT NULL DEFAULT 0,
    next_eligible_us INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS alert_episode_by_group ON alert_episode (group_id, id);
CREATE TABLE IF NOT EXISTS alert_occurrence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cursor TEXT NOT NULL UNIQUE REFERENCES error_occurrence(cursor) ON DELETE CASCADE,
    episode_id INTEGER NOT NULL REFERENCES alert_episode(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS alert_occurrence_by_episode ON alert_occurrence (episode_id);
CREATE TABLE IF NOT EXISTS alert_delivery_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_accepted_us INTEGER,
    retry_at_us INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO alert_delivery_state (id) VALUES (1);
CREATE TABLE IF NOT EXISTS alert_outbox (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    expires_us INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS alert_outbox_episode (
    episode_id INTEGER PRIMARY KEY REFERENCES alert_episode(id) ON DELETE CASCADE,
    outbox_id INTEGER NOT NULL DEFAULT 1 REFERENCES alert_outbox(id) ON DELETE CASCADE,
    through_id INTEGER NOT NULL
);
"""


def record(connection: sqlite3.Connection, group_id: int, cursor: str, seen_us: int, excerpt: str) -> None:
    episode = connection.execute(
        """SELECT id, last_seen_us, sent_count FROM alert_episode
           WHERE group_id = ? ORDER BY id DESC LIMIT 1""", (group_id,),
    ).fetchone()
    if episode is None or seen_us - episode[1] >= _INACTIVITY_US:
        episode_id = connection.execute(
            "INSERT INTO alert_episode (group_id, last_seen_us, excerpt) VALUES (?, ?, ?)",
            (group_id, seen_us, excerpt),
        ).lastrowid
    else:
        episode_id, last_seen_us, sent_count = episode
        if seen_us >= last_seen_us:
            connection.execute(
                "UPDATE alert_episode SET last_seen_us = ?, excerpt = ? WHERE id = ?",
                (seen_us, excerpt, episode_id),
            )
        if sent_count == len(_COOLDOWNS_US):
            return

    connection.execute(
        "INSERT INTO alert_occurrence (cursor, episode_id) VALUES (?, ?)", (cursor, episode_id),
    )


def count_expiring(connection: sqlite3.Connection, cutoff: int) -> int:
    return connection.execute(
        """SELECT COUNT(*)
           FROM alert_occurrence AS a
           JOIN error_occurrence AS o ON o.cursor = a.cursor
           LEFT JOIN alert_outbox_episode AS b ON b.episode_id = a.episode_id
           WHERE o.realtime_us < ? AND (b.through_id IS NULL OR a.id > b.through_id)""",
        (cutoff,),
    ).fetchone()[0]


def prune_episodes(connection: sqlite3.Connection, cutoff: int) -> None:
    connection.execute(
        """DELETE FROM alert_episode WHERE last_seen_us < ?
           AND NOT EXISTS (SELECT 1 FROM alert_occurrence WHERE episode_id = alert_episode.id)
           AND NOT EXISTS (SELECT 1 FROM alert_outbox_episode WHERE episode_id = alert_episode.id)""",
        (cutoff,),
    )


def prepare(
    connection: sqlite3.Connection, now_us: int, retention_us: int,
) -> tuple[str, str, int] | None:
    expired = connection.execute("DELETE FROM alert_outbox WHERE expires_us < ?", (now_us,))
    if expired.rowcount:
        _LOG.warning("An undelivered error email expired from the outbox")

    if throttled(connection, now_us):
        return None

    last_accepted, retry_at = connection.execute(
        "SELECT last_accepted_us, retry_at_us FROM alert_delivery_state WHERE id = 1",
    ).fetchone()
    if now_us < retry_at or (last_accepted is not None and now_us < last_accepted + _GLOBAL_INTERVAL_US):
        return None

    pending = connection.execute("SELECT subject, body, attempts FROM alert_outbox").fetchone()
    if pending is None:
        pending = _create_outbox(connection, now_us, retention_us)
    if pending is None:
        return None

    subject, body, attempts = pending
    attempts += 1
    connection.execute("UPDATE alert_outbox SET attempts = ? WHERE id = 1", (attempts,))
    # Reserve a retry before I/O, including when a process dies during the request.
    postpone(connection, now_us + retry_delay_us(attempts))
    return subject, body, attempts


def postpone(connection: sqlite3.Connection, retry_at_us: int) -> None:
    connection.execute(
        "UPDATE alert_delivery_state SET retry_at_us = ? WHERE id = 1", (retry_at_us,),
    )


def accepted(connection: sqlite3.Connection, now_us: int) -> None:
    connection.execute(
        """DELETE FROM alert_occurrence
           WHERE id <= (SELECT through_id FROM alert_outbox_episode
                        WHERE episode_id = alert_occurrence.episode_id)""",
    )
    connection.execute(
        """UPDATE alert_episode SET sent_count = sent_count + 1,
               next_eligible_us = CASE sent_count WHEN 0 THEN ? WHEN 1 THEN ? WHEN 2 THEN ? ELSE 0 END
           WHERE id IN (SELECT episode_id FROM alert_outbox_episode)""",
        tuple(now_us + delay for delay in _COOLDOWNS_US[1:]),
    )
    connection.execute(
        """DELETE FROM alert_occurrence WHERE episode_id IN (
               SELECT id FROM alert_episode WHERE sent_count = ?
               AND id IN (SELECT episode_id FROM alert_outbox_episode)
           )""",
        (len(_COOLDOWNS_US),),
    )
    connection.execute("DELETE FROM alert_outbox WHERE id = 1")
    connection.execute(
        "UPDATE alert_delivery_state SET last_accepted_us = ?, retry_at_us = 0 WHERE id = 1",
        (now_us,),
    )


def _create_outbox(
    connection: sqlite3.Connection, now_us: int, retention_us: int,
) -> tuple[str, str, int] | None:
    rows = connection.execute(
        """SELECT e.id, g.container_id, g.container_name, e.excerpt,
                  MIN(o.realtime_us) AS first_us, MAX(o.realtime_us) AS last_us,
                  COUNT(*), MAX(a.id)
           FROM alert_occurrence AS a
           JOIN error_occurrence AS o ON o.cursor = a.cursor
           JOIN alert_episode AS e ON e.id = a.episode_id
           JOIN error_group AS g ON g.id = e.group_id
           WHERE e.next_eligible_us <= ? AND o.realtime_us >= ?
           GROUP BY e.id
           ORDER BY first_us, e.id""",
        (now_us, now_us - retention_us),
    )
    blocks = []
    remaining_bytes = MAX_BODY_BYTES - 256  # Reserve room for the totals.
    group_count = occurrence_count = omitted_groups = omitted_occurrences = 0
    expires_us = None
    for episode_id, container_id, name, excerpt, first_us, last_us, count, through_id in rows:
        if expires_us is None:
            expires_us = first_us + retention_us
            connection.execute(
                "INSERT INTO alert_outbox (id, subject, body, expires_us) VALUES (1, '', '', ?)",
                (expires_us,),
            )
        connection.execute(
            "INSERT INTO alert_outbox_episode (episode_id, through_id) VALUES (?, ?)",
            (episode_id, through_id),
        )
        group_count += 1
        occurrence_count += count
        if omitted_groups == 0:
            block = format_group(container_id, name, excerpt, first_us, last_us, count)
            size = len(block.encode("utf-8"))
            if size <= remaining_bytes:
                blocks.append(block)
                remaining_bytes -= size
                continue
        omitted_groups += 1
        omitted_occurrences += count

    if expires_us is None:
        return None
    subject = f"Journal Watchdog: {occurrence_count} error occurrence(s)"
    header = f"{occurrence_count} error occurrence(s) in {group_count} group(s).\n"
    if omitted_groups:
        header += f"Omitted for size: {omitted_groups} group(s), {omitted_occurrences} occurrence(s).\n"
    body = header + "".join(blocks)
    connection.execute("UPDATE alert_outbox SET subject = ?, body = ? WHERE id = 1", (subject, body))
    return subject, body, 0
