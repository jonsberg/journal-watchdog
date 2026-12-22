"""Deterministic fixtures and a network guard for the test suite."""

import socket
import unittest
from unittest.mock import patch

from journal_reader import JournalEntry


SECOND = 1_000_000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
DAY = 24 * HOUR
NOW = 1_800_000_000 * SECOND


class OfflineTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        error = AssertionError("Unexpected network access in a test")
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=error))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=error))
        self.enterContext(patch.object(socket.socket, "connect_ex", side_effect=error))


def entry(
    message="ERROR storage unavailable", *, cursor="record", at=NOW, container="app", **fields,
):
    return JournalEntry(cursor, at, container, container, message, **{
        "partial_message": False,
        "partial_id": None,
        "partial_ordinal": None,
        "partial_last": False,
        **fields,
    })
