# Journal Watchdog

Journal Watchdog reads Docker logs from the host's system journal. It batches application errors into Microsoft Graph emails and sends a daily report at 08:00 host local time. It runs on Ubuntu 24.04 or newer using Python 3.11+ and its standard library.

## Prerequisites

- The containers to monitor must use Docker's `journald` logging driver. Check an existing container with `docker inspect --format '{{.HostConfig.LogConfig.Type}}' CONTAINER`. Set `journald` when creating a container or as the Docker daemon default. Existing containers must be recreated to adopt a different driver. [Docker logging driver configuration](https://docs.docker.com/engine/logging/configure/)
- Keep at least one full reporting window in the system journal. Persistent journald storage helps retain coverage across reboots. Only the latest completed daily window is reported.
- The host needs DNS and outbound HTTPS access to `login.microsoftonline.com` and `graph.microsoft.com`.

## Microsoft 365 setup

Create a dedicated Microsoft Entra application and client secret. In Exchange Online, register the application's service principal using the object ID shown under **Enterprise applications**. Assign the `Application Mail.Send` role with a custom resource scope that matches only the sender mailbox. Use `Test-ServicePrincipalAuthorization` to verify that the sender is in scope and a second mailbox is out of scope. Remove any overlapping, unscoped Microsoft Graph `Mail.Send` application grant in Entra because the grants are additive and the Exchange test only checks Exchange RBAC. [Exchange Online Application RBAC](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac)

## Install on the Docker host

From this checkout, create the service user and install the application and unit.

```sh
sudo useradd --system --user-group --home-dir /var/lib/journal-watchdog \
  --shell /usr/sbin/nologin journal-watchdog
sudo install -d -m 0755 /opt/journal-watchdog
sudo install -m 0644 monitor.py journal_reader.py error_detection.py \
  graph_mail.py mail_format.py /opt/journal-watchdog/
sudo install -m 0644 journal-watchdog.service /etc/systemd/system/journal-watchdog.service
```

On first install, create the root-only configuration file. Preserve the existing file when upgrading.

```sh
sudo install -d -m 0700 /etc/journal-watchdog
sudo install -m 0600 journal-watchdog.env.example /etc/journal-watchdog/journal-watchdog.env
sudoedit /etc/journal-watchdog/journal-watchdog.env
```

Fill in `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `MAIL_FROM`, and `MAIL_TO`. Use the client secret **value** and the mailbox address authorized by Exchange RBAC for `MAIL_FROM`. Keep the credentials file outside the checkout. Optionally add `IGNORE_CONTAINERS=caddy,sail-proxy-*` (comma-separated names or shell-style glob patterns; leading slashes on Docker names are ignored). Matching containers are excluded from both alerts and reports. The empty default monitors all containers.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now journal-watchdog.service
sudo systemctl status journal-watchdog.service
sudo journalctl -u journal-watchdog.service -n 50 --no-pager
```

The unit grants journal access through `systemd-journal` and creates a private state directory at `/var/lib/journal-watchdog`. The two-table `watchdog.sqlite` stores only time checkpoints and error hashes with cooldown timestamps and counters. No log text, per-occurrence records or queued email bodies are stored. Hashes expire after seven days of inactivity.

To upgrade, reinstall the five Python files and service unit, then run `sudo systemctl daemon-reload` and `sudo systemctl restart journal-watchdog.service`. Restart after editing the environment file.

**Upgrading from the original outbox-based implementation:** the new service uses a fresh `watchdog.sqlite`; previous cooldowns are intentionally not migrated. The old `state.sqlite` is no longer read. After stopping the old service, confirm you no longer need its saved state, then remove that file (and its SQLite sidecars if present). The system journal is unaffected. The obsolete installed Python modules can also be removed.

## Operation

- Poll every five minutes and send at most one aggregated alert per polling window. On startup, scan no more than the most recent five minutes; no historical alert replay. The daily report covers the latest completed reporting window independently.
- Identical errors follow the original 15-minute, one-hour and six-hour repeat cooldowns before going to reports only. A 24-hour gap between occurrences resets the sequence. A noisy container with distinct errors may still cause an email every five minutes; ignore it explicitly if desired.
- Daily report at the first polling cycle after 08:00 host local time. Reports read journald directly, count all detected errors (except ignored containers), and mark detectable gaps. Only the latest completed window is reported, not a series of missed reports.
- Mail is best-effort: a failure is written to the monitor's own journal, and the checkpoint and cooldown still advance. No retry, outbox or delivery guarantee.
- One representative excerpt is held in memory per error group, capped at 200 groups per window; additional occurrences are counted but not shown individually. Email size is bounded. Generic secret redaction is best-effort; do not log sensitive data.
- The daily scan runs synchronously after alert polling, so very large daily journals can delay the next alert cycle.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Service exits during startup | Inspect `sudo journalctl -u journal-watchdog.service -b --no-pager` for missing configuration or startup errors. Confirm that the unit, system account, and root-owned environment file exist. |
| No container logs or incomplete coverage | Check the container's logging driver and journal retention. Run the command below with the service's user and group access. An empty result can mean the container has written no logs to the retained journal. |
| Token endpoint returns HTTP 400 or 401 | Verify the tenant ID, application client ID, and client secret value and expiry. Restart after correcting the environment file. |
| Graph sendMail returns HTTP 403 | Confirm that `MAIL_FROM` is the intended Exchange mailbox and is in scope for the application's `Application Mail.Send` assignment. |
| Network failures or HTTP 429 | Check HTTPS and DNS connectivity. The service logs the failure and continues; the failed email is not retried. |
| SQLite errors | Check disk space and the service user's access to `/var/lib/journal-watchdog`. Preserve the database when investigating. |

```sh
sudo runuser -u journal-watchdog -g journal-watchdog -G systemd-journal -- \
  journalctl --system --no-pager -n 5 CONTAINER_NAME=CONTAINER
```

## Run the tests

From the checkout, run `python3 -B -m unittest discover -v`. The suite uses journal fixtures, temporary SQLite databases, and mocked HTTP and mail delivery. Socket connections and DNS lookups are blocked during tests.
