"""Send plain-text mail through Microsoft Graph using client credentials."""

import http.client
import json
import os
import re
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class MailError(RuntimeError):
    """A delivery failure with safe diagnostics and optional retry guidance."""

    def __init__(
        self, message: str, *, status: int | None = None,
        transient: bool = True, retry_after: float = 0,
    ):
        super().__init__(message)
        self.status = status
        self.transient = transient
        self.retry_after = retry_after


def retry_delay_us(attempt: int, failure: MailError | None = None) -> int:
    seconds = min(3600, 60 * 2 ** min(attempt - 1, 6))
    if failure is not None:
        seconds = max(seconds if failure.transient else 3600, failure.retry_after)
    return int(seconds * 1_000_000)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GraphMailer:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str, sender: str, recipient: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", tenant_id):
            raise ValueError("Invalid GRAPH_TENANT_ID")
        self._token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
        self._send_url = f"https://graph.microsoft.com/v1.0/users/{quote(sender, safe='')}/sendMail"
        self._recipient = recipient
        self._credentials = urlencode({
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
            "client_id": client_id,
            "client_secret": client_secret,
        }).encode("ascii")
        self._opener = build_opener(_NoRedirect())
        self._token = ""
        self._refresh_at = 0.0

    @classmethod
    def from_env(cls):
        names = ("GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET", "MAIL_FROM", "MAIL_TO")
        values = [os.environ.get(name, "") for name in names]
        missing = [name for name, value in zip(names, values) if not value.strip()]
        if missing:
            raise ValueError("Missing mail configuration: " + ", ".join(missing))
        return cls(*values)

    def send(self, subject: str, body: str) -> None:
        """Return when Graph accepts the message."""
        payload = json.dumps({
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": self._recipient}}],
            },
        }, ensure_ascii=False).encode("utf-8")

        token = self._access_token()
        try:
            self._send(payload, token)
        except MailError as exc:
            if exc.status != 401 or exc.retry_after:
                raise
            self._refresh_at = 0
            self._send(payload, self._access_token())

    def _send(self, payload: bytes, token: str) -> None:
        request = Request(self._send_url, data=payload, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        })
        self._post(request, "sendMail", 202)

    def _access_token(self) -> str:
        started = time.monotonic()
        if started < self._refresh_at:
            return self._token

        request = Request(self._token_url, data=self._credentials, headers={
            "Content-Type": "application/x-www-form-urlencoded",
        })
        raw = self._post(request, "token endpoint", 200)
        try:
            data = json.loads(raw)
            token = data["access_token"]
            lifetime = int(data["expires_in"])
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
                raise ValueError("Invalid bearer token")
            if lifetime <= 0:
                raise ValueError("Invalid expiration")
            self._refresh_at = started + lifetime - min(60, lifetime / 2)
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            raise MailError("Invalid response from token endpoint") from None
        self._token = token
        return token

    def _post(self, request: Request, endpoint: str, expected: int) -> bytes:
        try:
            with self._opener.open(request, timeout=15) as response:
                if response.status != expected:
                    raise MailError(f"Unexpected HTTP {response.status} from {endpoint}")
                if expected == 200:
                    limit = 64 * 1024
                    body = response.read(limit + 1)
                    if len(body) > limit:
                        raise MailError("Oversized response from token endpoint")
                    return body
                return b""
        except HTTPError as exc:
            with exc:
                status = exc.code
                delay = _retry_after(exc.headers.get("Retry-After"))
            raise MailError(
                f"HTTP {status} from {endpoint}", status=status,
                transient=status in (408, 429) or 500 <= status < 600,
                retry_after=delay,
            ) from None
        except (URLError, OSError, http.client.HTTPException):
            raise MailError(f"Network failure contacting {endpoint}") from None


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        # Delays longer than retention already outlive the pending email.
        return min(int(value.lstrip("0")[:12] or "0"), 10**9)
    try:
        retry_at = parsedate_to_datetime(value).timestamp()
        return max(0, retry_at - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0
