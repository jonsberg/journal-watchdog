"""Identify application errors and derive a stable fingerprint for their messages."""

import hashlib
import json
import re
from dataclasses import dataclass

from journal_reader import JournalEntry


_ERROR_LEVELS = {"error", "err", "fatal", "critical", "crit", "panic", "alert", "emerg", "emergency"}
_OTHER_LEVELS = {"trace", "debug", "info", "information", "notice", "warn", "warning"}
_LEVEL_FIELDS = ("severitytext", "severity", "loglevel", "levelname", "level")
_LEVEL = "|".join(sorted(_ERROR_LEVELS | _OTHER_LEVELS, key=lambda level: (-len(level), level)))
_TIMESTAMP = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
_TIME_PREFIX = re.compile(rf"^(?:\[{_TIMESTAMP}\]|{_TIMESTAMP})\s+")
_TEXT_LEVEL = re.compile(
    rf"^\[\s*(?P<bracket>(?i:{_LEVEL}))\s*\]\s*"
    rf"|^(?P<label>(?i:{_LEVEL})):\s*"
    rf"|^(?P<bare>{_LEVEL.upper()})(?:\s+|$)"
)
_LOGFMT_FIELD = re.compile(
    r"""(?P<key>[A-Za-z_][\w.-]*)="""
    r"""(?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"']+)(?:\s+|$)"""
)
_EXCEPTION = re.compile(r"^(?:(?:[A-Za-z_]\w*)\.)*(?:[A-Za-z_]\w*)?(?:Exception|Error)(?::|$)")
_TRACEBACK_HEADER = "Traceback (most recent call last):"
_UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.IGNORECASE)
_REQUEST_ID = re.compile(
    r"\b((?:request|trace|span|correlation)[_-]?id\s*[:=]\s*)[\w.-]+", re.IGNORECASE
)
_SECRET_FIELD = re.compile(
    r'''(\b(?:password|passwd|(?:client[_-]?)?secret|(?:access[_-]?|refresh[_-]?)?token|'''
    r'''api[_-]?key|authorization|cookie|set-cookie)\b["']?\s*[:=]\s*)'''
    r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:(?:Bearer|Basic)\s+)?[^\s,;}\]]+)''',
    re.IGNORECASE,
)
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)
_COOKIE_HEADER = re.compile(
    r"(?<![\w-])((?:set-cookie|cookie)[ \t]*:[ \t]*)[^\r\n]*", re.IGNORECASE,
)
_MAX_EXCERPT = 4096


@dataclass(frozen=True)
class DetectedError:
    fingerprint: str
    excerpt: str


def detect_error(entry: JournalEntry) -> DetectedError | None:
    # Continuation fragments may start with ordinary text that looks like a level.
    if entry.partial_ordinal is not None and entry.partial_ordinal > 1:
        return None

    fields = _json_object(entry.message)
    log_fields = fields.get("log")
    structured = {**log_fields, **fields} if isinstance(log_fields, dict) else fields
    level = _structured_error(structured)
    if level is None:
        level = _structured_error(entry.severity_fields)

    message = _first_string(fields, ("message", "msg", "body")) or entry.message
    stack = _first_string(fields, ("stack_trace", "stacktrace", "stack"))
    excerpt = message
    if stack and stack not in message:
        excerpt = f"{message}\n{stack}"

    headline, text_level = _text_headline(message)
    if level is None:
        level = text_level
    if level is None:
        level = bool(_EXCEPTION.match(headline)) or _traceback_summary(excerpt) is not None
    if not level:
        return None

    if not headline:
        continuation = message.lstrip().partition("\n")[2].lstrip().partition("\n")[0]
        headline = _traceback_summary(excerpt) or continuation or "error"
    elif headline == _TRACEBACK_HEADER:
        headline = _traceback_summary(excerpt) or headline
    normalized = _REQUEST_ID.sub(r"\1<id>", _redact(headline))
    normalized = _UUID.sub("<uuid>", normalized)
    normalized = " ".join(normalized.split())
    fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    excerpt = _redact(excerpt)
    if len(excerpt) > _MAX_EXCERPT:
        excerpt = excerpt[:_MAX_EXCERPT - 1] + "…"
    return DetectedError(fingerprint, excerpt)


def _json_object(message: str) -> dict:
    if not message.lstrip().startswith("{"):
        return {}
    try:
        value = json.loads(message)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _first_string(fields: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = fields.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _structured_error(fields: dict) -> bool | None:
    levels = {re.sub(r"[._-]", "", key.lower()): value for key, value in fields.items()}
    for key in _LEVEL_FIELDS:
        value = levels.get(key)
        if isinstance(value, str):
            name = value.strip().lower()
            if name in _ERROR_LEVELS | _OTHER_LEVELS:
                return name in _ERROR_LEVELS
    # OTel assigns severity numbers 17–24 to ERROR and FATAL. Numeric
    # values in generic level fields have no common meaning.
    number = levels.get("severitynumber")
    if isinstance(number, str) and re.fullmatch(r"[0-9]{1,2}", number):
        number = int(number)
    if type(number) is int and 1 <= number <= 24:
        return number >= 17
    return None


def _text_headline(message: str) -> tuple[str, bool | None]:
    lines = message.lstrip().splitlines()
    if not lines:
        return "", None
    first = _TIME_PREFIX.sub("", lines[0].strip())
    match = _TEXT_LEVEL.match(first)
    if match:
        level = next(value for value in match.groups() if value is not None)
        return first[match.end():].strip(), level.lower() in _ERROR_LEVELS
    fields, remainder = _logfmt_fields(first)
    level = _structured_error(fields)
    if level is None:
        return first, None
    return _first_string(fields, ("message", "msg")) or remainder or first, level


def _logfmt_fields(line: str) -> tuple[dict[str, str], str]:
    fields = {}
    offset = 0
    while match := _LOGFMT_FIELD.match(line, offset):
        value = match["value"]
        if value.startswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                value = value[1:-1]
        elif value.startswith("'"):
            value = value[1:-1]
        fields[match["key"].lower()] = value
        offset = match.end()
    return fields, line[offset:]


def _traceback_summary(message: str) -> str | None:
    lines = message.splitlines()
    if not any(line.strip() == _TRACEBACK_HEADER for line in lines):
        return None
    for line in reversed(lines):
        if _EXCEPTION.match(line):
            return line
    return None


def redact_cookie_headers(text: str) -> str:
    return _COOKIE_HEADER.sub(r"\1<redacted>", text)


def _redact(text: str) -> str:
    text = redact_cookie_headers(text)
    text = _SECRET_FIELD.sub(r"\1<redacted>", text)
    text = _BEARER.sub("Bearer <redacted>", text)
    return text.encode("utf-8", errors="replace").decode("utf-8")
