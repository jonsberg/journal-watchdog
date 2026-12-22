"""Run live journal polling, alert delivery, and daily reporting."""

import logging
import os
import signal
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event

from daily_report import DailyReporter
from error_state import ErrorState
from graph_mail import GraphMailer
from journal_reader import JournalReadError, JournalReader


_LOG = logging.getLogger(__name__)
_POLL_SECONDS = 60
_CATCH_UP_SECONDS = 1
_MAX_BATCHES_PER_CYCLE = 10
_STATE_DIR = Path("/var/lib/journal-watchdog")


def _poll(reader: JournalReader, state: ErrorState, stop: Event) -> bool:
    """Commit a bounded set of batches and indicate whether catch-up should continue."""
    for _ in range(_MAX_BATCHES_PER_CYCLE):
        if stop.is_set():
            return False
        try:
            batch = state.poll(reader)
        except (JournalReadError, TimeoutExpired, OSError, sqlite3.OperationalError) as exc:
            _LOG.warning("Journal poll failed: %s", exc)
            return False
        if batch.gap:
            _LOG.warning("%s", batch.gap)
        if not batch.has_more:
            return False
    return True


def _send_report(reporter: DailyReporter, reader: JournalReader, mailer: GraphMailer) -> None:
    try:
        if reporter.deliver(reader, mailer):
            _LOG.info("Microsoft Graph accepted the daily report")
    except (OSError, sqlite3.OperationalError) as exc:
        _LOG.warning("Daily report processing failed: %s", exc)


def run(state_dir: Path, stop: Event) -> None:
    alert_mailer = GraphMailer.from_env()
    # Each worker owns its HTTP client and token cache.
    report_mailer = GraphMailer.from_env()
    os.environ.pop("GRAPH_CLIENT_SECRET", None)

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    database = state_dir / "state.sqlite"
    state = ErrorState(database)
    reporter = DailyReporter(database)
    reader = JournalReader()

    _LOG.info("Journal Watchdog started")
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="daily-report") as reports:
        report = None
        next_report = 0.0
        while not stop.is_set():
            cycle_started = time.monotonic()
            if report is not None and report.done():
                report.result()
                report = None
            if report is None and cycle_started >= next_report:
                report = reports.submit(_send_report, reporter, reader, report_mailer)
                next_report = cycle_started + _POLL_SECONDS

            catching_up = _poll(reader, state, stop)
            if stop.is_set():
                break
            try:
                if state.deliver_alerts(alert_mailer):
                    _LOG.info("Microsoft Graph accepted an error alert")
            except (OSError, sqlite3.OperationalError) as exc:
                _LOG.warning("Error alert processing failed: %s", exc)

            delay = _CATCH_UP_SECONDS if catching_up else max(
                0, cycle_started + _POLL_SECONDS - time.monotonic(),
            )
            stop.wait(delay)
    _LOG.info("Journal Watchdog stopped")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = Event()

    def request_stop(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    state_dir = Path(os.environ.get("STATE_DIRECTORY") or _STATE_DIR)
    try:
        run(state_dir, stop)
    except ValueError as exc:
        _LOG.error("Invalid configuration: %s", exc)
        return os.EX_CONFIG
    except (OSError, sqlite3.Error) as exc:
        _LOG.error("Monitor could not run: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
