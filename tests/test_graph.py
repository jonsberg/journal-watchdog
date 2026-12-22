import io
import json
from email.message import Message
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from unittest.mock import patch

from graph_mail import GraphMailer, MailError
from tests.support import OfflineTestCase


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

    def test_no_retry_on_failed_email_and_refresh_on_next_attempt(self):
        self.http.side_effect = [token("initial"), http_error(401), token("second"), response(202)]
        with self.assertRaisesRegex(MailError, "HTTP 401"):
            self.mailer.send("alert", "first")
        self.assertEqual(self.http.call_count, 2)
        self.mailer.send("alert", "second")
        self.assertEqual(self.http.call_count, 4)

    def test_errors_do_not_disclose_response_body(self):
        self.http.side_effect = [token(), http_error(429), http_error(503),
                                 http_error(403), URLError("private network detail")]
        for _ in range(4):
            with self.assertRaises(MailError) as failure:
                self.mailer.send("alert", "test confidential body")
            self.assertNotIn("private", str(failure.exception))
            self.assertNotIn("confidential", str(failure.exception))

    def test_malformed_token_and_unexpected_send_success_status_are_failures(self):
        self.http.side_effect = [response(200, b"not-json"), token(), response(200)]
        with self.assertRaisesRegex(MailError, "Invalid response"):
            self.mailer.send("alert", "body")
        with self.assertRaisesRegex(MailError, "Unexpected HTTP 200"):
            self.mailer.send("alert", "body")

