import sqlite3
import tracemalloc
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from daily_report import DailyReporter
from error_state import ErrorState
from graph_mail import MailError
from journal_reader import JournalBatch, JournalReadError
from mail_format import MAX_BODY_BYTES
from tests.support import HOUR, MINUTE, SECOND, OfflineTestCase, entry


class DailyReportTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        temp = self.enterContext(TemporaryDirectory())
        self.path = Path(temp) / "state.sqlite"
        self.zone = ZoneInfo("Europe/Berlin")
        self.reporter = DailyReporter(self.path, zone=self.zone)
        self.now = self.local(2026, 3, 29)
        self.reader = Mock()
        self.reader.read_window.return_value = [JournalBatch((), "quiet")]
        self.mailer = Mock()

    def local(self, year, month, day, hour=8):
        return int(datetime(year, month, day, hour, tzinfo=self.zone).timestamp()) * SECOND

    def deliver(self):
        return self.reporter.deliver(self.reader, self.mailer, clock=lambda: self.now)

    def test_dst_windows_are_anchored_at_eight_local_time(self):
        for start, end, hours in (
            (self.local(2026, 3, 28), self.local(2026, 3, 29), 23),
            (self.local(2026, 10, 24), self.local(2026, 10, 25), 25),
        ):
            with self.subTest(hours=hours):
                self.reporter = DailyReporter(self.path.with_name(f"dst-{hours}.sqlite"), zone=self.zone)
                self.now = end
                self.assertEqual(end - start, hours * HOUR)
                self.assertTrue(self.deliver())
                self.reader.read_window.assert_called_with(start, end)
                self.assertFalse(self.deliver())

    def test_restart_catches_up_closed_windows_once_in_order(self):
        self.assertTrue(self.deliver())
        self.reporter = DailyReporter(self.path, zone=self.zone)
        self.now = self.local(2026, 4, 1, 7)
        for day in ("2026-03-30", "2026-03-31"):
            self.assertTrue(self.deliver())
            subject, body = self.mailer.send.call_args.args
            self.assertIn(day, subject)
            self.assertIn("No errors detected.", body)
        self.assertFalse(self.deliver())
        self.now = self.local(2026, 4, 1)
        self.assertTrue(self.deliver())
        self.assertIn("2026-04-01", self.mailer.send.call_args.args[0])

    def test_counts_journal_errors_independently_of_live_state_and_bounds_output(self):
        start = self.local(2026, 3, 28)
        alerts = ErrorState(self.path)
        alert_reader = Mock()
        first = entry("ERROR password=mock-secret", cursor="live", at=start)
        alert_reader.read.return_value = JournalBatch((first,), "live")
        alerts.poll(alert_reader, now_us=start)
        self.assertTrue(alerts.deliver_alerts(Mock(), clock=lambda: start))

        records = [first, entry("ERROR password=another-secret", at=start + 1, cursor="suppressed")]
        records.extend(entry(f"ERROR unique {index} " + "é" * 4100, cursor=f"unique-{index}",
                             at=start + 2, container="other") for index in range(40))
        self.reader.read_window.return_value = [JournalBatch(tuple(records), "end")]
        self.assertTrue(self.deliver())
        subject, body = self.mailer.send.call_args.args
        self.assertIn("42 error occurrence(s) in 41 group(s)", body)
        self.assertIn("app (app): 2", body)
        self.assertIn("other (other): 40", body)
        self.assertIn("journalctl", body)
        self.assertIn("Omitted group details", body)
        self.assertIn("<redacted>", body)
        self.assertNotIn("another-secret", body)
        self.assertLessEqual(len(body.encode("utf-8")), MAX_BODY_BYTES)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT cursor FROM journal_cursor").fetchone()[0], "live")

    def test_high_cardinality_scan_keeps_counts_and_bounds_python_memory(self):
        start = self.local(2026, 3, 28)

        def scan():
            yield JournalBatch((entry("ERROR request_id=new repeated", cursor="new", at=start + 2,
                                      container="worker"),), "new")
            for offset in range(0, 1500, 25):
                yield JournalBatch(tuple(
                    entry(f"ERROR unique {index} " + "x" * 4000, cursor=str(index), at=start)
                    for index in range(offset, offset + 25)
                ), str(offset))
            yield JournalBatch((entry("ERROR request_id=old repeated", cursor="old", at=start + 1,
                                      container="worker"),), "old")

        self.reader.read_window.return_value = scan()
        tracemalloc.start()
        try:
            self.assertTrue(self.deliver())
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # Holding all excerpts alone would take over 5 MiB for this fixture.
        self.assertLess(peak, 3 * 1024 * 1024)
        _, body = self.mailer.send.call_args.args
        self.assertIn("Observed 1502 error occurrence(s) in 1501 group(s) across 2 container(s).", body)
        self.assertIn("worker (worker): 2", body)
        self.assertIn("ERROR request_id=new repeated", body)
        self.assertNotIn("ERROR request_id=old repeated", body)
        self.assertIn("Omitted group details:", body)
        self.assertLessEqual(len(body.encode("utf-8")), MAX_BODY_BYTES)

    def test_distinguishes_no_errors_from_missing_journal(self):
        self.reader.read_window.return_value = [
            JournalBatch((), None, "No system journal records were available in this window."),
        ]
        self.assertTrue(self.deliver())
        subject, body = self.mailer.send.call_args.args
        self.assertIn("incomplete journal", subject)
        self.assertIn("No system journal records", body)
        self.assertIn("total is unknown", body)
        self.assertNotIn("No errors detected.", body)

    def test_interrupted_scan_reports_partial_counts(self):
        def incomplete_scan():
            yield JournalBatch((entry("ERROR observed", at=self.now - SECOND),), "first")
            raise JournalReadError("read interrupted")

        self.reader.read_window.return_value = incomplete_scan()
        with self.assertLogs("daily_report", level="WARNING"):
            self.assertTrue(self.deliver())
        subject, body = self.mailer.send.call_args.args
        self.assertIn("incomplete journal", subject)
        self.assertIn("Observed 1 error occurrence(s)", body)

    def test_failed_report_is_replayed_after_restart_without_scanning_again(self):
        self.mailer.send.side_effect = MailError("503", retry_after=120)
        with self.assertLogs("daily_report", level="WARNING"):
            self.assertFalse(self.deliver())
        first_payload = self.mailer.send.call_args.args
        self.reporter = DailyReporter(self.path, zone=self.zone)
        self.mailer.send.side_effect = None
        self.now += 120 * SECOND - 1
        self.assertFalse(self.deliver())
        self.now += 1
        self.assertTrue(self.deliver())
        self.assertEqual(first_payload, self.mailer.send.call_args.args)
        self.reader.read_window.assert_called_once()
        self.assertFalse(self.deliver())

    def test_pending_report_from_older_version_is_redacted_before_send(self):
        self.mailer.send.side_effect = MailError("network failure")
        with self.assertLogs("daily_report", level="WARNING"):
            self.assertFalse(self.deliver())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE daily_report_outbox SET body = ?", (
                "ERROR response headers: Set-Cookie: <redacted>; refresh=mock-refresh\nnext line",))
        self.reporter = DailyReporter(self.path, zone=self.zone)
        self.mailer.send.side_effect = None
        self.now += MINUTE
        self.assertTrue(self.deliver())
        self.assertEqual(self.mailer.send.call_args.args[1],
                         "ERROR response headers: Set-Cookie: <redacted>\nnext line")

    def test_expired_report_and_older_windows_are_reported_as_skipped(self):
        self.mailer.send.side_effect = MailError("failure")
        with self.assertLogs("daily_report", level="WARNING"):
            self.assertFalse(self.deliver())
        self.now = self.local(2026, 4, 9)
        self.mailer.send.side_effect = None
        with self.assertLogs("daily_report", level="WARNING") as logs:
            self.assertTrue(self.deliver())
        self.assertIn("undelivered daily report expired", "\n".join(logs.output))
        subject, body = self.mailer.send.call_args.args
        self.assertIn("2026-04-03", subject)
        self.assertIn("Catch-up limit", body)
        self.assertIn("2026-03-28", body)
