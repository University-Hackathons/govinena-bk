# Decision history and farmer feedback

## What is stored
- `decision_records`: one immutable snapshot per farmer-requested recommendation (`agent_runs.origin = 'farmer'`) and per monitoring revision. Columns `crop_*`, `quantity_kg`, `recommended_market_*`, `estimated_net_lkr`, `recommended_at`, `snapshot`, `snapshot_sha256` and `captured_at` are write-once. An SQLAlchemy `before_update` guard raises `ImmutableSnapshotError`, and `snapshot_verified` in API responses compares the stored SHA-256 against the snapshot to detect changes made outside the ORM.
- The snapshot holds the formula version, assessment time, constraints, batch facts, the recommended option (price observation, arrival, saleable quantity, gross, costs, net, assumptions), alternatives, excluded markets and the explanation. Revisions also store the trigger, the baseline net and the improvement.
- `decision_events`: an append-only audit trail (`recommendation_recorded`, `decision_accepted|rejected|modified`, `superseded`, `outcome_recorded`, `outcome_updated` with before/after values).
- `sale_outcomes`: optional farmer-reported sale date, market (catalog ID or free text), quantity, price, transport and other costs, and notes. There is one per produce batch, with optimistic `version` control.

## Capture
- Snapshots are taken when a farmer run completes (`execute_run`) and when monitoring proposes a revision.
- Accept/reject decisions are mirrored from `AgentRuns.decide` and `MonitoringService.decide`. Accepting a revision marks the previous record `superseded_by_id`.
- All hooks use `safe_record`, so a history failure never breaks recommendations or monitoring.
- Reading the list runs `sync_farmer`, which backfills any record a hook missed.
- Agent runs started internally by monitoring (`origin = 'monitoring'`) are not shown as separate recommendations.

## Outcome calculation (reported actuals, kept separate from estimates)
- gross = quantity_sold × price_per_kg
- net = gross − transport − other costs (other costs default to 0)
- difference = net − estimated net. The percentage is relative to the estimate and is only given when the estimate is above 0.
- Net needs quantity, price and transport. `status` is `complete` only when sale date, market, quantity, price and transport are all present; otherwise it is `incomplete` (with `missing_fields`) or `not_recorded`.
- Validation:
  - The sale date must include a timezone, must not be in the future, and must not be before harvest.
  - Quantity must not exceed the batch quantity.
  - A catalog market and a free-text market cannot both be given.
  - Money has at most 2 decimals and quantity at most 3.
- Recording an outcome does not change the produce batch status.

The agent does **not** learn from feedback automatically. Every response carries this disclosure.

## API (`/api/v1/decision-history`, authenticated, `Cache-Control: private, no-store`)
| Method | Path | Notes |
|---|---|---|
| GET | `` | Filters `crop_id`, `market_id` (recommended or reported market), `date_from`/`date_to` (Sri Lanka dates), `decision`, `outcome_status`; `page`, `page_size` ≤ 50 |
| GET | `/{id}` | Detail, snapshot and audit trail. Another farmer's record returns 404 |
| POST | `/{id}/decision` | `{decision: "modified", note}` |
| PUT | `/{id}/outcome` | Partial values allowed; `expected_version` is required for updates (409 on mismatch or if the batch's sale is already reported) |

Migration: `a12_decision_history` (three tables, RLS on PostgreSQL, `agent_runs.origin` with server default `farmer`).
