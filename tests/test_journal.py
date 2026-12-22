import json
from subprocess import CompletedProcess
from unittest.mock import patch

from error_detection import detect_error
from journal_reader import JournalReadError, JournalReader
from tests.support import OfflineTestCase, entry


def row(cursor, at=1_000_000, **fields):
    return {"__CURSOR": cursor, "__REALTIME_TIMESTAMP": str(at), **fields}


def output(*rows):
    return CompletedProcess([], 0, "\n".join(json.dumps(row, ensure_ascii=False) for row in rows), "")


class JournalReaderTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.run_journalctl = self.enterContext(patch("journal_reader.subprocess.run"))
        self.reader = JournalReader(batch_size=2)

    def test_window_discovers_docker_and_preserves_binary_and_multiline(self):
        self.run_journalctl.side_effect = [
            output(row("host", 1_000_000, MESSAGE="ERROR host"),
                   row("docker", 1_500_000, CONTAINER_ID="app", MESSAGE=[[65, 255], "other"],
                       CONTAINER_PARTIAL_ORDINAL="1")),
            output(row("older", 999_999)),
            output(row("docker", 1_500_000),
                   row("self", 1_600_000, CONTAINER_ID="excluded", MESSAGE="ERROR watchdog",
                       _SYSTEMD_UNIT="journal-watchdog.service")),
        ]
        batches = list(self.reader.read_window(1_000_000, 2_000_000))
        record, = [e for batch in batches for e in batch.entries]
        self.assertEqual(record.message, "A\ufffd\nother")
        self.assertEqual(record.partial_ordinal, 1)

    def test_invalid_json_and_missing_cursor(self):
        for result in (CompletedProcess([], 0, "{invalid", ""),
                       output({"MESSAGE": "no cursor"})):
            with self.subTest(result=result):
                self.run_journalctl.return_value = result
                with self.assertRaises(JournalReadError):
                    list(self.reader.read_window(1_000_000, 2_000_000))

    def test_window_paginates_without_double_counting_the_anchor_or_end_boundary(self):
        first = row("first", 1_000_000, CONTAINER_ID="app", MESSAGE="ERROR x")
        anchor = row("anchor", 1_500_000, CONTAINER_ID="app", MESSAGE="ERROR x")
        last = row("last", 1_999_999, CONTAINER_ID="app", MESSAGE="ERROR x")
        outside = row("outside", 2_000_000, CONTAINER_ID="app", MESSAGE="ERROR x")
        self.run_journalctl.side_effect = [
            output(first, anchor), output(row("older", 999_999)), output(anchor, last, outside),
        ]
        batches = list(self.reader.read_window(1_000_000, 2_000_000))
        self.assertEqual([e.cursor for batch in batches for e in batch.entries], ["first", "anchor", "last"])
        self.assertTrue(all(batch.gap is None for batch in batches))
        first_command, _, resume = (call.args[0] for call in self.run_journalctl.call_args_list)
        self.assertIn("--since=@1.000000", first_command)
        self.assertIn("--until=@1.999999", resume)
        self.assertIn("--cursor=anchor", resume)
        self.assertFalse(any(arg.startswith("--since=") for arg in resume))

    def test_window_records_missing_data_and_cursor_loss(self):
        first = row("first", 1_500_000)
        anchor = row("anchor", 1_800_000)
        self.run_journalctl.side_effect = [
            output(first, anchor), output(first), output(row("next", 1_900_000)),
        ]
        first_batch, last_batch = self.reader.read_window(1_000_000, 2_000_000)
        self.assertIn("oldest retained", first_batch.gap)
        self.assertIn("cursor was lost", last_batch.gap)
        self.run_journalctl.side_effect = None
        self.run_journalctl.return_value = output()
        missing, = self.reader.read_window(1_000_000, 2_000_000)
        self.assertIn("No system journal records", missing.gap)


class ErrorDetectionTests(OfflineTestCase):
    def test_structured_levels_and_conservative_text_matches(self):
        cases = [
            ('{"level":"fatal","msg":"shutdown"}', {}, True),
            ('{"log":{"level":"ERROR"},"message":"failed"}', {}, True),
            ('{"severity_number":17,"body":"failed"}', {}, True),
            ('{"severity_number":16,"body":"ordinary"}', {}, False),
            ('{"level":"INFO","message":"ERROR: example"}', {}, False),
            ("literal payload", {"severity_fields": {"SEVERITY_TEXT": "ERROR"}}, True),
            ("completed", {"severity_fields": {"PRIORITY": "3"}}, False),
            ("2026-03-29T08:00:00Z [ERROR] failed", {}, True),
            ('level=error msg="operation failed"', {}, True),
            ("app.RequestException: failed", {}, True),
            ("request failed with status 503", {}, False),
            ("an error appeared in the documentation", {}, False),
            ("ERROR continuation", {"partial_ordinal": 2}, False),
        ]
        for message, fields, is_error in cases:
            with self.subTest(message=message):
                self.assertEqual(detect_error(entry(message, **fields)) is not None, is_error)

    def test_multiline_exception_and_structured_stack_remain_in_excerpt(self):
        stack = 'Traceback (most recent call last):\n  File "main.py", line 7\nValueError: bad input'
        self.assertEqual(detect_error(entry(stack)).excerpt, stack)
        message = json.dumps({"level": "error", "message": "failed", "stack_trace": stack})
        self.assertEqual(detect_error(entry(message)).excerpt, "failed\n" + stack)

    def test_fingerprints_group_request_ids_and_uuids_without_losing_excerpt(self):
        first = "ERROR request_id=req-123 storage 4c3a14bc-d838-4eb6-82cf-554aa2413949 unavailable"
        second = "ERROR request_id=req-456 storage 669bb001-e497-4a2d-b56e-d46669664051 unavailable"
        self.assertEqual(detect_error(entry(first)).fingerprint, detect_error(entry(second)).fingerprint)
        self.assertNotEqual(detect_error(entry(first)).fingerprint,
                            detect_error(entry(second.replace("unavailable", "full"))).fingerprint)
        self.assertEqual(detect_error(entry(first)).excerpt, first)

    def test_obvious_secrets_are_redacted_before_fingerprinting_and_truncation(self):
        first = ('ERROR password="test password" client_secret=mock-secret api_key=mock-key '
                 'Authorization: Bearer mock.token\nrefresh-token=mock-refresh')
        second = first.replace("test password", "different password")
        error = detect_error(entry(first + "\n" + "x" * 5000))
        for value in ("test password", "mock-secret", "mock-key", "mock.token", "mock-refresh"):
            self.assertNotIn(value, error.excerpt)
        self.assertGreaterEqual(error.excerpt.count("<redacted>"), 5)
        self.assertTrue(error.excerpt.endswith("…"))
        self.assertLessEqual(len(error.excerpt), 4096)
        self.assertEqual(error.fingerprint, detect_error(entry(second)).fingerprint)

    def test_cookie_header_redacts_all_values(self):
        message = ("ERROR upstream request failed\n"
                   "Cookie: session=mock-session; preference=mock-preference\n"
                   "Set-Cookie: id=mock-id; Path=/\n"
                   "response status 502")
        excerpt = detect_error(entry(message)).excerpt
        self.assertIn("Cookie: <redacted>\nSet-Cookie: <redacted>\nresponse status 502", excerpt)
        for value in ("mock-session", "mock-preference", "mock-id"):
            self.assertNotIn(value, excerpt)

    def test_inline_cookie_headers_redact_every_value_and_group_repeats(self):
        message = ("ERROR upstream request failed, cOoKiE: locale=mock-locale; session=mock-session\r\n"
                   "response headers: Set-Cookie: id=mock-id; refresh=mock-refresh\n"
                   "response status 502")
        error = detect_error(entry(message))
        self.assertEqual(error.excerpt, "ERROR upstream request failed, cOoKiE: <redacted>\r\n"
                         "response headers: Set-Cookie: <redacted>\nresponse status 502")
        self.assertEqual(error.fingerprint, detect_error(entry(message.replace("mock-", "next-"))).fingerprint)
