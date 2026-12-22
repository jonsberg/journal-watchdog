"""Coordinate sends and service-wide backoff for the configured Graph mailbox."""

import fcntl
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from graph_mail import MailError


SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_throttle (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    through_us INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO mail_throttle (id) VALUES (1);
"""


@contextmanager
def send_slot(database: Path, *, wait: bool = False) -> Iterator[bool]:
    """Keep the deadline check, request and outcome under one cross-process lock."""
    lock_path = database.with_name(database.name + ".mail.lock")
    mode = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
    with lock_path.open("ab") as lock:
        try:
            fcntl.flock(lock, mode)
        except BlockingIOError:
            yield False
        else:
            yield True


def throttled(connection: sqlite3.Connection, now_us: int) -> bool:
    through_us, = connection.execute("SELECT through_us FROM mail_throttle WHERE id = 1").fetchone()
    return now_us < through_us


def record_failure(
    connection: sqlite3.Connection, now_us: int, failure: MailError, delay_us: int,
) -> None:
    # A 429 without Retry-After still needs a shared pause. Otherwise share
    # the server's deadline and leave per-message backoff with its outbox.
    shared_delay_us = delay_us if failure.status == 429 else int(failure.retry_after * 1_000_000)
    if shared_delay_us > 0:
        connection.execute(
            "UPDATE mail_throttle SET through_us = MAX(through_us, ?) WHERE id = 1",
            (now_us + shared_delay_us,),
        )
