# Journal Watchdog — simplified implementation

## Goal
Read Docker container logs directly from host journald and send useful error emails and one daily report through Microsoft Graph. Standalone, application-agnostic, Python standard library only. No system metrics, backend, Docker socket, AI, external database, exposed ports or application-specific rules.

## Behaviour
- Poll every five minutes from the last completed time checkpoint. On startup, look back no more than five minutes. Discover containers automatically.
- Detect structured ERROR/FATAL levels and conventional severity markers; do not treat arbitrary mentions of error or HTTP status codes as severity.
- Optionally ignore container names/IDs or glob patterns through the single comma-separated IGNORE_CONTAINERS environment variable. The default is empty.
- Aggregate detected errors by container ID and normalized message fingerprint in memory. Forward representative original excerpts (redacted), container identity, occurrence count, first/last timestamps, and a journalctl command. No interpretation or guessed causes.
- Send no more than one batched alert per five-minute polling window. Repeat cooldowns per fingerprint: 15 minutes, 1 hour, 6 hours, then daily only. Reset after a 24-hour gap. Only new occurrences can trigger alerts.
- At 08:00 host local time, scan the latest completed daily window directly from journald. Count all detected errors in that window, even suppressed alerts, except ignored containers. No historical daily-report catch-up.
- Best-effort Graph mail: attempt once, log failures, move on. No retry queue, persisted mail, delivery redundancy or acknowledgement tracking.

## State
Two SQLite tables only: checkpoint (poll and daily report time boundaries) and fingerprint (hash, last seen, last attempt, attempt count). Prune inactive fingerprints after seven days. Do not copy any log text or individual error occurrence to the database. Journald is the source of truth; reports and email summaries are assembled in memory (bounded group details and email size, omitted occurrences counted).

## Deployment
Five modules, one systemd unit, five required Graph environment variables and the optional ignore list. Use scoped Exchange Application RBAC for the dedicated sender mailbox. Keep the environment file private. No separate notifier service.

## Tests and limitations
Test severity detection, time-window scans, Graph client, aggregation and cooldowns, expiry, ignore list, report once-per-window behavior, and no retry on failed mail. No real emails in tests. A failed send is lost by design, reboot/downtime can skip older alerts, rotation can limit daily report coverage, and a synchronous daily scan may delay polling. Distinct errors may produce one alert per five minutes; ignored containers are excluded entirely.
