---
id: 46
title: Prod health watch — periodic check of healthz + error rate, alert to coordinator
owner: claude-sonnet (coordinator t1b)
depends-on: [45]
branch: task/46-prod-health-watch
---
## Why
Eli 2026-12-12: after a prod update the coordinator curls healthz once. Nobody
notices sync failures until Eli does.
## Scope
- Add `scripts/prod-watch.sh`, run every 10 min from a user systemd timer on
  the desktop (no sudo). The unit files and install steps go in the report.
  It checks:
  - healthz;
  - the count of 5xx/exceptions in `docker compose logs --since 10m` (project
    `shpindex`);
  - new diagnostics `crash` rows.
- On failure it appends to `~/factory/logs/prod-alerts.log` and, if hc is
  available, runs `hc send t1b '<one-line alert>'`. It is read-only against
  prod: no restarts.
## Gates
shellcheck. Dry run against dev (8028) with an injected failure.
