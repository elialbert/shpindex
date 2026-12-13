---
id: 47
title: Diagnostics — accept kinds crash / metrics / report
owner: claude-sonnet (coordinator t1b)
depends-on: [45]
branch: task/47-diagnostics-kinds
---
## Why
vreader 0189 (MetricKit crash/hang/launch reports) and 0190 ("Report a problem")
upload through the 0188 uploader as new kinds. Task 45 only accepts perf|log.
## Scope
- Allow kinds `crash`, `metrics`, `report` in POST /v1/diagnostics (same caps,
  idempotency, retention and allow-list as today). `report` rows are exempt from
  the 30-day prune (keep 1 year) since they are explicit user reports.
- `scripts/diagnostics-dump.sh --kind` accepts the new kinds.
- Spec §25: list the kinds and the `report` retention in one or two lines.
- prod-watch (task 46) already alerts on `kind='crash'` rows; nothing to change there.
## Gates
Tests: each new kind accepted; unknown kind still 422; report rows survive prune.
ruff + full pytest. Migration only if the kind is a DB enum/check constraint.
