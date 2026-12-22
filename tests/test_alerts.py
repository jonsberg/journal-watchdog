import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from error_detection import detect_error
from error_state import ErrorState
from graph_mail import MailError
from journal_reader import JournalBatch
from mail_format import MAX_BODY_BYTES
from tests.support import DAY, HOUR, MINUTE, NOW, SECOND, OfflineTestCase, entry


class AlertTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        temp = self.enterContext(TemporaryDirectory())
        self.path = Path(temp) / "state.sqlite"
        self.state = ErrorState(self.path)
        self.now = NOW
        self.reader = Mock()
        self.mailer = Mock()
        self.sequence = 0

    def poll(self, *records, cursor=None):
        self.reader.read.return_value = JournalBatch(records, cursor or records[-1].cursor)
        self.state.poll(self.reader, now_us=self.now)

    def record(self, message="ERROR storage unavailable", container="app"):
        self.sequence += 1
        return entry(message, cursor=f"cursor-{self.sequence}", at=self.now, container=container)

    def deliver(self):
        return self.state.deliver_alerts(self.mailer, clock=lambda: self.now)

    def value(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchone()[0]

    def test_journal_replay_is_deduplicated_and_cursor_survives_restart(self):
        first = self.record("ERROR request_id=req-1 storage unavailable")
        self.poll(first)
        self.state = ErrorState(self.path)
        self.now += SECOND
        last = self.record("ERROR request_id=req-2 storage unavailable")
        self.poll(first, last)
        self.reader.read.assert_called_with(first.cursor)
        group, = self.state.groups()
        self.assertEqual((group.first_realtime_us, group.last_realtime_us, group.count), (NOW, self.now, 2))
        self.assertTrue(self.deliver())
        self.assertIn("2 error occurrence(s) in 1 group(s)", self.mailer.send.call_args.args[1])
        self.assertFalse(self.deliver())

    def test_failed_batch_rolls_back_both_checkpoint_and_alert_state(self):
        first = self.record()
        second = self.record("ERROR different issue")
        with patch("error_state.detect_error", side_effect=[detect_error(first), ValueError("fixture")]):
            with self.assertRaisesRegex(ValueError, "fixture"):
                self.poll(first, second)
        self.assertIsNone(self.value("SELECT cursor FROM journal_cursor"))
        self.assertEqual(self.state.groups(), [])
        self.assertFalse(self.deliver())
        self.mailer.send.assert_not_called()
        self.poll(first, second)
        self.assertEqual(self.value("SELECT cursor FROM journal_cursor"), second.cursor)
        self.assertTrue(self.deliver())

    def test_global_batching_spans_containers_and_rate_limit_survives_restart(self):
        self.poll(self.record(container="web"), self.record(container="worker"))
        self.assertTrue(self.deliver())
        body = self.mailer.send.call_args.args[1]
        self.assertIn("Container: web (web)", body)
        self.assertIn("Container: worker (worker)", body)
        self.now += SECOND
        self.poll(self.record(container="database"))
        self.state = ErrorState(self.path)
        self.now = NOW + 5 * MINUTE - 1
        self.assertFalse(self.deliver())
        self.now += 1
        self.assertTrue(self.deliver())
        self.assertIn("Container: database", self.mailer.send.call_args.args[1])
        self.assertEqual(self.mailer.send.call_count, 2)

    def test_progressive_cooldowns_require_new_occurrences_and_reset_after_inactivity(self):
        self.poll(self.record())
        self.assertTrue(self.deliver())
        for cooldown in (15 * MINUTE, HOUR, 6 * HOUR):
            with self.subTest(cooldown=cooldown):
                self.now += cooldown - 1
                self.poll(self.record())
                self.assertFalse(self.deliver())
                self.now += 1
                self.assertTrue(self.deliver())

        self.now += 6 * HOUR
        self.assertFalse(self.deliver())
        self.poll(self.record())
        self.assertFalse(self.deliver())
        self.assertEqual(self.mailer.send.call_count, 4)
        self.assertEqual(self.state.groups()[0].count, 5)
        self.now += DAY
        self.poll(self.record())
        self.assertTrue(self.deliver())
        self.now += 15 * MINUTE
        self.assertFalse(self.deliver())
        self.assertEqual(self.mailer.send.call_count, 5)

    def test_pending_payload_retries_unchanged_and_success_keeps_new_occurrences(self):
        self.poll(self.record())
        self.mailer.send.side_effect = MailError("HTTP 429", status=429, retry_after=420)
        with self.assertLogs("error_state", level="WARNING"):
            self.assertFalse(self.deliver())
        payload = self.mailer.send.call_args.args
        self.state = ErrorState(self.path)
        self.now += 7 * MINUTE - 1
        self.poll(self.record())
        self.assertFalse(self.deliver())
        self.now += 1
        accepted_at = self.now
        self.mailer.send.side_effect = None
        self.assertTrue(self.deliver())
        self.assertEqual(self.mailer.send.call_args.args, payload)
        self.now = accepted_at + 15 * MINUTE - 1
        self.assertFalse(self.deliver())
        self.now += 1
        self.assertTrue(self.deliver())
        self.assertIn("1 error occurrence(s)", self.mailer.send.call_args.args[0])

    def test_pending_alert_from_older_version_is_redacted_before_send(self):
        self.poll(self.record())
        self.mailer.send.side_effect = MailError("network failure")
        with self.assertLogs("error_state", level="WARNING"):
            self.assertFalse(self.deliver())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE alert_outbox SET body = ?", (
                "ERROR request failed, Cookie: <redacted>; session=mock-session\nnext line",))
        self.state = ErrorState(self.path)
        self.mailer.send.side_effect = None
        self.now += MINUTE
        self.assertTrue(self.deliver())
        self.assertEqual(self.mailer.send.call_args.args[1], "ERROR request failed, Cookie: <redacted>\nnext line")

    def test_journal_can_commit_while_sending_and_another_sender_is_excluded(self):
        self.poll(self.record(container="web"))

        def while_sending(subject, body):
            self.poll(self.record(container="worker"))
            self.assertFalse(ErrorState(self.path).deliver_alerts(self.mailer, clock=lambda: self.now))

        self.mailer.send.side_effect = while_sending
        self.assertTrue(self.deliver())
        self.mailer.send.side_effect = None
        self.now += 5 * MINUTE
        self.assertTrue(self.deliver())
        subject, body = self.mailer.send.call_args.args
        self.assertIn("Container: worker", body)
        self.assertNotIn("Container: web", body)
        self.assertEqual(self.mailer.send.call_count, 2)

    def test_expired_outbox_is_logged_and_preserves_checkpoint(self):
        stale = self.record()
        self.poll(stale)
        self.mailer.send.side_effect = MailError("network failure")
        with self.assertLogs("error_state", level="WARNING"):
            self.assertFalse(self.deliver())
        self.now += 7 * DAY + SECOND
        with self.assertLogs("alert_state", level="WARNING") as logs:
            self.assertFalse(self.deliver())
        self.assertIn("undelivered error email expired", logs.output[0])
        self.assertEqual(self.state.groups(), [])
        self.assertEqual(self.value("SELECT COUNT(*) FROM alert_outbox"), 0)
        self.assertEqual(self.value("SELECT cursor FROM journal_cursor"), stale.cursor)

    def test_high_cardinality_sends_one_bounded_email_per_window_without_dropping_counts(self):
        for burst in range(3):
            records = [self.record(f"ERROR unique {burst}-{index} " + "é" * 4100, f"app-{index % 2}")
                       for index in range(30)]
            self.poll(*records)
            self.assertTrue(self.deliver())
            subject, body = self.mailer.send.call_args.args
            self.assertIn("30 error occurrence(s)", subject)
            self.assertIn("Omitted for size", body)
            self.assertLessEqual(len(body.encode("utf-8")), MAX_BODY_BYTES)
            self.assertFalse(self.deliver())
            self.now += 5 * MINUTE
        self.assertEqual(self.mailer.send.call_count, 3)
        self.assertEqual(sum(group.count for group in self.state.groups()), 90)
