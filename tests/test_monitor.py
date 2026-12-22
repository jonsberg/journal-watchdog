import sqlite3
from unittest.mock import Mock, patch

import monitor
from graph_mail import MailError
from journal_reader import JournalBatch
from tests.support import OfflineTestCase, entry, NOW, MINUTE, DAY


class MonitorTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(monitor.SCHEMA)
        self.reader = Mock()
        self.mailer = Mock()

    def records(self, *entries):
        self.reader.read_window.return_value = [JournalBatch(entries, "end")]

    def poll(self, now=NOW, patterns=()):
        monitor.poll(self.db, self.reader, self.mailer, patterns, now)

    def test_batch_dedup_and_no_log_text_in_database(self):
        self.records(entry(at=NOW-1), entry(at=NOW-2), entry("ERROR second", container="other", at=NOW-3))
        self.poll()
        self.mailer.send.assert_called_once()
        subject, body = self.mailer.send.call_args.args
        self.assertIn("3 error", subject)
        self.assertIn("Occurrences: 2", body)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM fingerprint").fetchone()[0], 2)
        self.assertNotIn("storage unavailable", "\n".join(self.db.iterdump()))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0], 2)

    def test_repeat_cooldown_and_rate_limit(self):
        self.records(entry(at=NOW-1))
        self.poll()
        self.poll(NOW + MINUTE)
        self.assertEqual(self.mailer.send.call_count, 1)
        self.records(entry(at=NOW+5*MINUTE-1))
        self.poll(NOW+5*MINUTE)
        self.assertEqual(self.mailer.send.call_count, 1)
        self.records(entry(at=NOW+15*MINUTE-1))
        self.poll(NOW+15*MINUTE)
        self.assertEqual(self.mailer.send.call_count, 2)

    def test_failed_email_is_not_retried(self):
        self.records(entry(at=NOW-1))
        self.mailer.send.side_effect = MailError("unavailable")
        self.poll()
        self.records()
        self.poll(NOW+5*MINUTE)
        self.assertEqual(self.mailer.send.call_count, 1)
        self.assertEqual(monitor.checkpoint(self.db, "poll"), NOW+5*MINUTE)

    def test_ignore_list_applies_to_alerts_and_reports(self):
        self.records(entry(container="caddy", at=NOW-1), entry("ERROR app", container="app", at=NOW-2))
        self.poll(patterns=("cad*",))
        self.assertIn("ERROR app", self.mailer.send.call_args.args[1])
        self.assertNotIn("caddy", self.mailer.send.call_args.args[1])
        monitor.report(self.db, self.reader, self.mailer, ("cad*",), NOW)
        self.assertNotIn("caddy", self.mailer.send.call_args.args[1])
        self.assertIn("app: 1", self.mailer.send.call_args.args[1])

    def test_report_sends_once_even_on_failure_and_no_errors(self):
        self.records()
        self.mailer.send.side_effect = MailError("unavailable")
        monitor.report(self.db, self.reader, self.mailer, (), NOW)
        monitor.report(self.db, self.reader, self.mailer, (), NOW+MINUTE)
        self.mailer.send.assert_called_once()
        self.assertIn("occurrences: 0", self.mailer.send.call_args.args[1])

    def test_rolling_cleanup_and_inactivity_reset(self):
        self.records(entry(at=NOW-1))
        self.poll()
        self.records(entry(at=NOW+DAY))
        self.poll(NOW+DAY+1)
        self.assertEqual(self.mailer.send.call_count, 2)
        self.records()
        self.poll(NOW+9*DAY)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM fingerprint").fetchone()[0], 0)

    def test_group_limit_bounds_details_without_dropping_counts(self):
        self.records(entry("ERROR a", at=NOW-1), entry("ERROR b", at=NOW-2))
        with patch.object(monitor, "MAX_GROUPS", 1):
            self.poll()
        self.assertIn("2 error", self.mailer.send.call_args.args[0])
        self.assertIn("without individual details: 1", self.mailer.send.call_args.args[1])

    def test_repeated_error_eventually_reports_only(self):
        for minutes in (0, 15, 75, 435, 795):
            now = NOW+minutes*MINUTE
            self.records(entry(at=now-1))
            self.poll(now)
        self.assertEqual(self.mailer.send.call_count, 4)
