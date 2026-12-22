import os
import sqlite3
import time
from contextlib import closing
from datetime import timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

import monitor
from daily_report import DailyReporter
from error_state import ErrorState
from graph_mail import MailError
from journal_reader import JournalBatch, JournalReadError
from tests.support import NOW, SECOND, OfflineTestCase, entry


class MonitorTests(OfflineTestCase):
    def test_graph_backoff_blocks_both_mail_workers_across_restarts(self):
        for first, status, retry_after, pause in (
            ("alert", 429, 600, 600),
            ("report", 429, 0, 60),
            ("report", 503, 300, 300),
        ):
            with self.subTest(first=first, status=status):
                with TemporaryDirectory() as temp:
                    self._check_shared_backoff(Path(temp) / "state.sqlite", first, status, retry_after, pause)

    def _check_shared_backoff(self, database, first, status, retry_after, pause):
        state = ErrorState(database)
        reporter = DailyReporter(database, zone=timezone.utc)
        reader = Mock()
        reader.read.return_value = JournalBatch((entry(),), "record")
        reader.read_window.return_value = [JournalBatch((), "quiet")]
        state.poll(reader, now_us=NOW)
        mailer = Mock()
        mailer.send.side_effect = MailError(f"HTTP {status}", status=status, retry_after=retry_after)
        with self.assertLogs(level="WARNING"):
            if first == "alert":
                self.assertFalse(state.deliver_alerts(mailer, clock=lambda: NOW))
            else:
                self.assertFalse(reporter.deliver(reader, mailer, clock=lambda: NOW))
        mailer.send.assert_called_once()

        state = ErrorState(database)
        reporter = DailyReporter(database, zone=timezone.utc)
        mailer.reset_mock(side_effect=True)
        deadline = NOW + pause * SECOND

        def deliver_other(now):
            if first == "alert":
                return reporter.deliver(reader, mailer, clock=lambda: now)
            return state.deliver_alerts(mailer, clock=lambda: now)

        self.assertFalse(deliver_other(deadline - 1))
        mailer.send.assert_not_called()
        self.assertTrue(deliver_other(deadline))
        mailer.send.assert_called_once()

    def test_runs_alert_and_report_delivery_and_commits_both_checkpoints(self):
        stop = Event()
        alert_accepted = Event()
        reader = Mock()
        alert_mailer = Mock()
        report_mailer = Mock()
        record = entry("ERROR monitor fixture", cursor="live", at=time.time_ns() // 1_000)

        def live_read(cursor):
            self.assertNotIn("GRAPH_CLIENT_SECRET", os.environ)
            return JournalBatch((record,) if cursor is None else (), record.cursor)

        def daily_read(start, end):
            if not alert_accepted.wait(3):
                stop.set()
                raise AssertionError("The live alert did not run during the daily scan")
            return [JournalBatch((), "quiet")]

        reader.read.side_effect = live_read
        reader.read_window.side_effect = daily_read
        alert_mailer.send.side_effect = lambda subject, body: alert_accepted.set()
        report_mailer.send.side_effect = lambda subject, body: stop.set()
        temp = self.enterContext(TemporaryDirectory())
        state_dir = Path(temp) / "state"
        with (
            patch.dict(os.environ, {"GRAPH_CLIENT_SECRET": "test-secret"}),
            patch("monitor.GraphMailer.from_env", side_effect=[alert_mailer, report_mailer]),
            patch("monitor.JournalReader", return_value=reader),
        ):
            monitor.run(state_dir, stop)
        alert_mailer.send.assert_called_once()
        report_mailer.send.assert_called_once()
        self.assertIn("monitor fixture", alert_mailer.send.call_args.args[1])
        self.assertIn("No errors detected.", report_mailer.send.call_args.args[1])
        with closing(sqlite3.connect(state_dir / "state.sqlite")) as db:
            self.assertEqual(db.execute("SELECT cursor FROM journal_cursor").fetchone()[0], "live")
            self.assertGreater(db.execute("SELECT through_us FROM daily_report_checkpoint").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM daily_report_outbox").fetchone()[0], 0)

    def test_poll_catch_up_is_bounded_and_journal_errors_are_logged(self):
        state = Mock()
        reader = Mock()
        state.poll.return_value = JournalBatch((), "busy", has_more=True)
        self.assertTrue(monitor._poll(reader, state, Event()))
        self.assertEqual(state.poll.call_count, monitor._MAX_BATCHES_PER_CYCLE)
        state.poll.side_effect = JournalReadError("journal unavailable")
        with self.assertLogs("monitor", level="WARNING") as logs:
            self.assertFalse(monitor._poll(reader, state, Event()))
        self.assertIn("journal unavailable", logs.output[0])
