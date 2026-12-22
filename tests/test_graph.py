import io
import json
from email.message import Message
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from unittest.mock import patch

from graph_mail import GraphMailer, MailError, retry_delay_us
from tests.support import OfflineTestCase, SECOND


def response(status, data=b""):
    result = io.BytesIO(data)
    result.status = status
    return result


def token(value="mock-token", expires_in=3600):
    return response(200, json.dumps({"access_token": value, "expires_in": expires_in}).encode())


def http_error(status, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://example.invalid", status, "private response", headers, io.BytesIO(b"private body"))


class GraphTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        build_opener = self.enterContext(patch("graph_mail.build_opener"))
        self.http = build_opener.return_value.open
        self.clock = self.enterContext(patch("graph_mail.time.monotonic", return_value=100))
        self.mailer = GraphMailer("test-tenant", "mock-client", "secret+&",
                                  "sender+tag@example.invalid", "recipient@example.invalid")

    def test_client_credentials_and_text_payload_use_cached_token(self):
        self.http.side_effect = [token(), response(202), response(202)]
        self.mailer.send("Test report", "first\nsecond é")
        self.mailer.send("Test alert", "body")
        auth, first, second = [call.args[0] for call in self.http.call_args_list]
        self.assertEqual(auth.full_url, "https://login.microsoftonline.com/test-tenant/oauth2/v2.0/token")
        self.assertEqual(parse_qs(auth.data.decode()), {
            "client_id": ["mock-client"], "client_secret": ["secret+&"],
            "scope": ["https://graph.microsoft.com/.default"], "grant_type": ["client_credentials"],
        })
        self.assertTrue(first.full_url.endswith("/users/sender%2Btag%40example.invalid/sendMail"))
        self.assertEqual(first.get_header("Authorization"), "Bearer mock-token")
        self.assertEqual(second.get_header("Authorization"), "Bearer mock-token")
        self.assertEqual(json.loads(first.data)["message"], {
            "subject": "Test report",
            "body": {"contentType": "Text", "content": "first\nsecond é"},
            "toRecipients": [{"emailAddress": {"address": "recipient@example.invalid"}}],
        })

    def test_refreshes_token_before_expiry_and_once_on_401(self):
        self.http.side_effect = [token("initial"), response(202), token("second"), http_error(401),
                                 token("third"), response(202)]
        self.mailer.send("alert", "first")
        self.clock.return_value += 3540
        self.mailer.send("alert", "second")
        calls = [call.args[0] for call in self.http.call_args_list]
        self.assertEqual([calls[index].get_header("Authorization") for index in (1, 3, 5)],
                         ["Bearer initial", "Bearer second", "Bearer third"])

    def test_graph_errors_classified_without_disclosing_response_bodies(self):
        self.http.side_effect = [
            token(), http_error(429, "360"), http_error(503),
            http_error(403), URLError("private network detail"),
        ]
        for status, transient, delay in ((429, True, 360), (503, True, 0), (403, False, 0), (None, True, 0)):
            with self.subTest(status=status):
                with self.assertRaises(MailError) as failure:
                    self.mailer.send("alert", "test confidential body")
                error = failure.exception
                self.assertEqual((error.status, error.transient, error.retry_after), (status, transient, delay))
                self.assertNotIn("private", str(error))
                self.assertNotIn("confidential", str(error))

    def test_token_failure_never_attempts_sendmail(self):
        self.http.side_effect = [http_error(429, "Thu, 01 Jan 1970 00:01:00 GMT")]
        with patch("graph_mail.time.time", return_value=10):
            with self.assertRaisesRegex(MailError, "token endpoint") as failure:
                self.mailer.send("alert", "body")
        self.assertEqual(failure.exception.retry_after, 50)
        self.http.assert_called_once()

    def test_malformed_token_and_unexpected_send_success_status_are_failures(self):
        self.http.side_effect = [response(200, b"not-json"), token(), response(200)]
        with self.assertRaisesRegex(MailError, "Invalid response"):
            self.mailer.send("alert", "body")
        with self.assertRaisesRegex(MailError, "Unexpected HTTP 200"):
            self.mailer.send("alert", "body")

    def test_retry_backoff_is_bounded_and_honors_longer_server_delay(self):
        self.assertEqual(retry_delay_us(1), 60 * SECOND)
        self.assertEqual(retry_delay_us(2), 120 * SECOND)
        self.assertEqual(retry_delay_us(20), 3600 * SECOND)
        self.assertEqual(retry_delay_us(1, MailError("403", transient=False)), 3600 * SECOND)
        self.assertEqual(retry_delay_us(1, MailError("429", retry_after=7200)), 7200 * SECOND)
