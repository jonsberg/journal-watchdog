# Journal Watchdog — implementation plan

## Goal
A standalone, low-maintenance Python utility that reads Docker container logs from host journald, sends timely error notifications and a daily log report via Microsoft Graph. No dependency on Sail or its backend.

## Scope
- Discover container log entries automatically using journald Docker metadata; no per-container configuration.
- Poll journalctl JSON output every 60 seconds by default, using a persisted journal cursor.
- Detect application ERROR/FATAL levels and exceptions using structured levels where available and conservative text matching otherwise. Do not assume journal PRIORITY reflects application severity.
- Aggregate repeated errors by container and normalized message fingerprint. Preserve original message, timestamps and associated stack trace where reliably identifiable.
- Send new errors on the next polling cycle; aggregate repeats and notify at most once per fingerprint per 15 minutes by default. Only send repeat notifications if new occurrences exist.
- Send a daily report at 08:00 host local time covering the preceding reporting period, including per-container error counts and grouped errors. Clearly distinguish no errors from missing or incomplete journal data.
- Include container identity, first and last occurrence timestamps, occurrence count, original error excerpt and a journalctl command for investigation. No guessed causes or remediation advice.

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
3. Graph mail delivery: token caching, plain-text email formatting, durable pending delivery, retries and deduplication cooldowns.
4. Daily reports: journal-based aggregation, reporting checkpoint, timezone handling, restart catch-up and incomplete-data reporting.
5. Deployment: monitor.py, journal-watchdog.service, example environment file without secrets, README installation and troubleshooting instructions. Harden systemd service and ensure journal permissions and writable state directory.
6. Tests: standard-library unittest fixtures for journal JSON, multiline exceptions, severity detection, deduplication, expiry, restarts, invalid cursors, Graph failures, daily reporting and sensitive data redaction. Mock network calls; no real emails in tests.

## Acceptance criteria
- A new container requires no configuration change.
- A detectable error produces an email within the next polling cycle under normal connectivity.
- Repeated identical errors do not flood the inbox; counts and timestamps remain accurate.
- Restarting the monitor does not lose committed cursor or pending notifications.
- Daily reports arrive even on days without errors and identify incomplete coverage.
- State remains bounded over time.
- No incoming ports or application backend dependencies.
- Installation requires only Graph credentials, sender/recipient and standard host setup.

## Defaults and limitations
60-second polling, 15-minute repeat cooldown, seven-day rolling retention and 08:00 daily reporting are initial implementation defaults, not user-mandated values. Generic log detection can miss errors or produce false positives. Journald retention must cover the report window; logs lost to rotation cannot be recovered. A complete host outage cannot be reported by this local utility. No implementation has been performed yet.
