# Farmer dashboard

`GET /api/v1/dashboard/summary` (authenticated, `Cache-Control: private, no-store`, 503 on storage errors). Every figure is scoped to the signed-in user.

| Section | Source and rules |
|---|---|
| `produce` | `produce_batches` with status `available` or `reserved`; kg by crop (available vs reserved), count past sell-by, and the next 5 sell-by dates |
| `monitoring` | `monitored_recommendations` with status `active` or `paused`; the 5 ending soonest, with the current market/estimate and whether a revision is pending |
| `recommendations` | Farmer-requested `agent_runs` only (monitoring-internal runs excluded); total, accepted, and the latest 5 |
| `notifications` | Unread count and count in the last 7 days |
| `outcomes` | Reported sale outcomes, using the same calculation as decision history. Totals and averages are `null` when no outcome has enough data, never `0`; each figure carries the number of records it is based on |
| `price_trends` | Verified imported wholesale observations over the last 30 Sri Lanka days, for up to 4 crops in active produce. Per day: median/min/max and the observation count. Days without observations are omitted (not zero), and future, null-price and non-wholesale rows are excluded. Capped at 5000 rows (`truncated`) |

`has_profile: false` tells the frontend to show profile onboarding.

Performance: a fixed number of grouped queries (no per-row queries). `tests/test_dashboard.py` asserts that the statement count does not grow with the number of records. Existing indexes are used (`ix_produce_batches_farmer_status`, `ix_market_prices_lookup`). There are no schema changes and no migration.
