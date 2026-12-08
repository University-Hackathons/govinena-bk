# Feature 10 — Continuous recommendation monitoring

Branch: `feature/monitoring`. Recommendations stay up to date: an accepted (or pending) completed agent run can be monitored until its deadline. When relevant verified prices change, the system re-evaluates. If another candidate market becomes meaningfully more profitable, it proposes a revised recommendation. The farmer does not need to ask for a new run. Nothing is sold, booked or paid.

## API (all owner-scoped, `private, no-store`, existing Supabase identity + revocation checks)

| Method | Path | Behavior |
| --- | --- | --- |
| POST | `/api/v1/monitoring` | `{agent_run_id, monitor_until?, check_interval_minutes? (5–1440), min_improvement_lkr? (0–10M), min_improvement_pct? (0–100)}` → 201. The run must be `completed`, not rejected, and owned. The batch must be available. `monitor_until` must be ≤ the batch `sell_by`. Only one live monitor per batch (409). |
| GET | `/api/v1/monitoring?status=` | List (max 100) with the current recommendation and the pending revision |
| GET | `/api/v1/monitoring/{id}` | Detail with events (timeline, latest 200) and revisions |
| POST | `/api/v1/monitoring/{id}/pause` · `/resume` · `/stop` | Body `{version}` (optimistic concurrency, 409 on mismatch). Repeating the same transition is idempotent. Resume after the deadline expires the monitor and returns 409. |
| POST | `/api/v1/monitoring/{id}/check` | Queues a manual check (or reuses a pending one), then runs a worker tick in the background. Returns 202. |
| POST | `/api/v1/monitoring/{id}/revisions/{rid}/decision` | `{action: accept\|reject}`. Accept re-checks the deadline, batch facts, active market/crop and price freshness. It records the decision only. |

Errors use the existing `{error:{code,message,details}}` envelope. Another farmer's IDs return 404. Storage errors return 503.

## Database — migration `a10_monitoring` (follows `a09_agent`)

- `monitored_recommendations`: farmer/batch/original-run FKs, `status` (active, paused, completed, expired, cancelled), `version`, frozen constraints, candidate markets, `monitor_until`, interval, thresholds, `last_checked_at`, `next_check_at`, `source_versions` + `source_fingerprint`, `current_recommendation`, `data_status`, `consecutive_failures`. `live_batch_id` is unique and set only while the monitor is active or paused.
- `monitoring_jobs`: a durable queue. `dedupe_key` is unique, plus `status`, `attempts`/`max_attempts`, `available_at`, `lease_until`/`lease_token` and `outcome`.
- `monitoring_events`: the timeline.
- `recommendation_revisions`: old/new snapshots, baseline net, improvement LKR/%, explanation, reasoning source, linked agent run, comparison, and source versions. Unique `(monitor_id, fingerprint)` and `(monitor_id, number)`.
- PostgreSQL RLS is enabled on all four tables without browser policies, matching the earlier tables.

## How evaluation works

1. **Triggers.** A successful price import queues jobs for the active monitors whose crop, candidate market, price type and exact grade match the new observations. Each worker tick also rescans active monitors' source fingerprints (fallback), and enqueues a periodic job when `next_check_at` is due. A job is queued only when the selectable-observation fingerprint changed. Older reports, other crops/markets/price types/grades, and duplicates never queue anything.
2. **Deterministic screen.** The existing `MarketComparisonService` (`persist=False`, manual/user-confirmed transport only, so no provider route output is retained) re-ranks candidates under the original constraints.
3. **Compare.** The new rank one's net is compared with the *current* market's net under the same assessment. If the current market is no longer eligible, the stored net is used instead. A revision requires `improvement ≥ min_improvement_lkr` **and** `pct ≥ min_improvement_pct`. An invalidated current recommendation bypasses the threshold.
4. **Agent only when needed.** For a material change, the existing LangGraph agent is reinvoked (a new `agent_runs` row) to produce the grounded explanation. Its market must equal the deterministic rank one. Otherwise, or if the agent is unavailable, a deterministic explanation is used and labelled. No-change, below-threshold, irrelevant and unavailable-data outcomes never call the agent or the LLM.
5. **No repeats.** Revision fingerprints are unique, so the same proposal is never raised twice, including after a rejection. A new proposal supersedes an older pending one.
6. **Stops.** The monitor never continues past `min(monitor_until, sell_by)`. A batch marked `sold`/`reserved` completes it; `archived`/`expired` expires it. Ending a monitor skips its pending jobs and supersedes pending revisions.
7. **No eligible market** sets `data_status=unavailable` and records a single event. The current recommendation is kept, and no figures are invented.

## Worker, retries and restarts

`MonitoringWorker.run_once()` expires due monitors, detects changes, schedules periodic jobs and processes up to 25 jobs. Claims are atomic conditional `UPDATE`s, and a monitor with a live running job is not claimed again. Other pending triggers for the same monitor are coalesced. On failure, the job retries with exponential backoff (30 s, 60 s, …) up to `max_attempts`. After that it is marked failed, a `check_failed` event is recorded, and the next periodic slot is scheduled. Jobs left `running` by a crashed process are reclaimed after `GOVINENA_MONITORING_JOB_LEASE_SECONDS`. The API lifespan starts the loop (except when `environment=test`). `python -m app.services.monitoring_worker [--loop]` runs a tick or a standalone worker. Several workers may run concurrently.

## Validation performed

- `ruff check` / `ruff format --check app tests migrations`: passed.
- `pytest -q`: **378 passed**, including 11 new tests in `tests/test_monitoring.py`.
- SQLite `alembic upgrade head` → `check` → `downgrade a09_agent` → `upgrade head`: passed. PostgreSQL offline SQL generated (4 tables + RLS). The configured Supabase database was unreachable (DNS), so no live PostgreSQL migration was run.
