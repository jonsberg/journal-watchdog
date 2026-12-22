# Journal Watchdog — implementation plan

## Goal
A standalone, low-maintenance Python utility that reads Docker container logs from host journald, sends timely error notifications and a daily log report via Microsoft Graph. No dependency on Sail or its backend.

## Scope
- Discover container log entries automatically using journald Docker metadata; no per-container configuration.
- Poll journalctl JSON output every 60 seconds by default, using a persisted journal cursor.
- Detect application ERROR/FATAL levels and exceptions using structured levels where available and conservative text matching otherwise. Do not assume journal PRIORITY reflects application severity.
- Aggregate repeated errors by container and normalized message fingerprint. Preserve original message, timestamps and associated stack trace where reliably identifiable.
- Batch eligible errors into one email across all containers, with a global minimum interval of five minutes between error emails. Send new errors on the next polling cycle if the global limit permits; otherwise queue them for the next eligible batch.
- Apply progressive per-fingerprint cooldowns: initial notification, then after 15 minutes, 1 hour, and 6 hours (each measured from the preceding successful notification), then daily report only. Only notify again if new occurrences exist. Reset after 24 hours without recurrence.
- Include all detected errors in daily reports, including suppressed occurrences.
- Send a daily report at 08:00 host local time covering the preceding reporting period, including per-container error counts and grouped errors. Clearly distinguish no errors from missing or incomplete journal data.
- Include container identity, first and last occurrence timestamps, occurrence count, original error excerpt and a journalctl command for investigation. No guessed causes or remediation advice.

## Application-agnostic noise control
Use generic structured severity fields and conventional severity markers. Do not treat arbitrary mentions of error or HTTP status codes alone as error severity. Normalize volatile metadata conservatively for fingerprinting while retaining original excerpts. No container-specific exclusions, application-specific parsers or special cases for Caddy, Java, SQLite or other technologies. Bound email size and summarize omitted groups with counts; retain full coverage in journal-based daily aggregation. Persist cooldown and global rate-limit state across restarts. A five-minute global limit alone does not prevent sustained noise from distinct fingerprints; document this limitation rather than silently dropping new errors.

## Non-goals
No system metrics, container health checks, uptime checks, AI, dashboards, public endpoints, inbound connections, additional containers, external database servers or application-specific rule configuration.

## Architecture
Python 3.11+ standard library only: subprocess, json, sqlite3, urllib.request, datetime, hashlib, re and logging as needed. Run directly on the Linux host under systemd with a dedicated unprivileged user and journal read access. No Docker socket required. All network traffic is outbound HTTPS to Microsoft Graph and Entra ID.

## Rolling state
Use a local SQLite database under /var/lib/journal-watchdog/ for cursor, deduplication, reporting checkpoints and pending deliveries. Default retention: seven days for completed error/delivery state; prune automatically. Bound stored excerpts and pending delivery retention; log explicitly if undelivered data expires. Do not duplicate the full journal. Keep cursor/checkpoint metadata independent of retention. Persist processed entries and cursor atomically; retain pending notifications across restarts. Retry transient Graph failures with bounded backoff and honor Retry-After. Graph acceptance is not proof of mailbox delivery; ambiguous network failures may cause duplicate emails.

## Microsoft Graph
Use OAuth client credentials and POST /v1.0/users/{sender}/sendMail. Cache access tokens in memory until near expiration. Use a dedicated application with sender-scoped Exchange Online Application RBAC; avoid overlapping unrestricted Mail.Send grants. Only configuration required: GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET, MAIL_FROM, MAIL_TO. Store credentials in a protected environment file, never in Git. Redact obvious secrets and sensitive fields from excerpts; do not promise perfect redaction of arbitrary log text.

## Implementation phases
1. Journal reader: automatic container identification, JSON parsing, cursor persistence, bounded batches, rotation/invalid cursor recovery with explicit gap reporting, multiline handling, self-log exclusion.
2. Error detection and SQLite state: conservative severity parsing, fingerprints, rolling cleanup, aggregation and atomic cursor advancement.
3. Graph mail delivery: token caching, plain-text email formatting, durable pending delivery, retries, progressive deduplication cooldowns, global batching and rate limiting.
4. Daily reports: journal-based aggregation, reporting checkpoint, timezone handling, restart catch-up and incomplete-data reporting.
5. Deployment: monitor.py, journal-watchdog.service, example environment file without secrets, README installation and troubleshooting instructions. Harden systemd service and ensure journal permissions and writable state directory.
6. Tests: standard-library unittest fixtures for journal JSON, multiline exceptions, severity detection, deduplication, progressive cooldowns, inactivity reset, global batching across containers, sustained high-cardinality noise, expiry, restarts, invalid cursors, Graph failures, daily reporting and sensitive data redaction. Mock network calls; no real emails in tests.

## Acceptance criteria
- A new container requires no configuration change.
- A new detectable error is eligible for the next polling cycle under normal connectivity, subject to the global five-minute rate limit.
- A burst of distinct errors across containers produces at most one aggregated error email per five minutes.
- Persistent identical errors progress through the cooldown schedule and eventually appear only in daily reports until reset by inactivity.
- Repeated identical errors do not flood the inbox; counts and timestamps remain accurate.
- Restarting the monitor does not lose committed cursor or pending notifications.
- Daily reports arrive even on days without errors and identify incomplete coverage.
- State remains bounded over time.
- No incoming ports or application backend dependencies.
- Installation requires only Graph credentials, sender/recipient and standard host setup.

## Defaults and limitations
60-second polling, five-minute global error email interval, progressive repeat cooldowns (15 minutes, 1 hour, 6 hours, then daily only), 24-hour inactivity reset, seven-day rolling retention and 08:00 daily reporting are initial implementation defaults, not user-mandated values. Generic log detection can miss errors or produce false positives. Journald retention must cover the report window; logs lost to rotation cannot be recovered. A complete host outage cannot be reported by this local utility.

## Implementation status

Phase 1 is implemented in `journal_reader.py` for Ubuntu 24.04 and newer. It reads forward in bounded batches, preserves multiline messages and Docker fragment metadata, and exposes a SQLite cursor checkpoint. A missing or invalid cursor produces a gap report and restarts the scan at the oldest retained entry, which can replay previously processed entries.

Phase 2 detects application errors from structured severity fields and conventional text markers. SQLite groups errors by container and fingerprint, uses journal cursors to avoid counting replays twice, and commits each batch with its cursor. Each group retains one bounded excerpt. Occurrences expire after seven days, and the checkpoint survives cleanup.

Phase 3 adds `GraphMailer.from_env()` and `ErrorState.deliver_alerts(mailer)` for the monitor to call after polling. New occurrences enter the alert queue in the same transaction as the journal cursor. The outbox persists a plain-text batch across restarts. Graph acceptance advances the per-error cooldown and starts the global five-minute interval. Batches that reach the body size limit include counts for omitted groups, and those counts participate in the cooldown.

Transient failures use exponential retry delays from one minute to one hour. Other HTTP failures retry hourly so a configuration fix can take effect. Longer `Retry-After` delays take precedence and survive restarts. A pending email expires when its oldest included occurrence reaches the seven-day retention boundary. Occurrences still within retention can then be included in a new batch. Alerts are queued for occurrences first committed with Phase 3 or later.

Phase 4 adds `DailyReporter(database).deliver(reader, mailer)` for the monitor loop. It reads the journal directly from one local 08:00 boundary to the next, including on daylight-saving transition days. The report counts errors independently of alert delivery and highlights unavailable journal data, retention gaps, and interrupted scans. Journald can omit records without exposing a detectable gap.

The first run sends the latest closed window. Later calls catch up one window at a time, oldest first, for windows that closed within the last seven days. The next report identifies any older windows skipped during catch-up. Each pending report is saved before sending, and Graph acceptance advances its independent reporting checkpoint.

Phase 5 adds `monitor.py`, the hardened systemd unit, a blank credentials template, and installation and troubleshooting instructions in the README. The monitor polls every 60 seconds when caught up and processes backlogs in bounded cycles. Daily scans run independently of live polling.

Phase 6 adds the standard-library suite under `tests/`. It uses journal and Graph fixtures, temporary SQLite databases, and mocked mail delivery. Run it with `python3 -B -m unittest discover -v`.
