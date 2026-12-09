# Feature 11 — Farmer notifications and alerts

Branch: `feature/notifications`. In-app notifications tell farmers when a recommendation is ready, a better market is found, a selling deadline is near, monitoring ends, or monitored data becomes unavailable. External delivery is optional, and none is enabled by default.

## API (owner-scoped, `private, no-store`, existing Supabase identity and revocation checks)

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/api/v1/notifications?unread_only=&category=&page=&page_size=` (≤50) | Newest first. Returns `{items, total, unread_count, page, page_size}`. Also tops up deadline reminders for the caller. |
| GET | `/api/v1/notifications/unread-count` | `{unread_count}` |
| POST | `/api/v1/notifications/{id}/read` | Idempotent. Another user's ID returns 404. |
| POST | `/api/v1/notifications/read-all` | `{updated, unread_count}` |
| GET / PUT | `/api/v1/notifications/preferences` | Five category toggles, `deadline_lead_hours` (1–168), `external_enabled`. PUT rejects unknown fields. Defaults apply until the first save. |

Each item has `category`, `severity` (info/success/warning/critical), `title`, `message`, `entity_type` (agent_run/monitor/produce_batch), `entity_id`, `produce_batch_id`, `created_at`, `read_at`/`read`, and a server-derived `link` (`/recommendations/{id}`, `/produce/{id}` or `/monitoring`).

## Database — migration `a11_notifications` (follows `a10_monitoring`)

- `notifications`: user FK (cascade), checked category/severity/entity type, message fields, entity IDs, unique `dedupe_key`, delivery outcomes, `created_at`, `read_at`. Indexed on `(user_id, created_at)` and `(user_id, read_at)`.
- `notification_preferences`: one row per user.
- PostgreSQL RLS is enabled on both tables without browser policies.

## Delivery service and events

`NotificationCenter` in `app/services/notification.py` is the single delivery service. It checks the user's preferences, skips an event whose `dedupe_key` already exists (a savepoint also covers concurrent publishers), and stores the in-app row. It then calls the optional channels if the farmer opted in. Channel failures are logged by type only and recorded in `delivery`; they never affect in-app delivery. Event flows publish through `safe_publish`, so a notification failure can never break a recommendation or a monitoring check. The demo's `NoOpNotificationService` is unchanged.

| Category | Source | Dedupe key |
| --- | --- | --- |
| Recommendation created | Farmer-started agent run completes with a recommendation. Runs reinvoked by monitoring are excluded. | `recommendation_created:{run}` |
| Better market detected | Monitoring stores a revision | `better_market:{monitor}:{revision fingerprint}` |
| Selling deadline approaching | Available batch whose `sell_by` falls within the farmer's lead time (worker tick and notification list) | `deadline:{batch}:{sell_by}` |
| Monitoring completed | Monitor completes (sold/reserved) or expires (deadline). A farmer's own Stop is excluded. | `monitoring_completed:{monitor}` |
| Data unavailable | Monitor changes to `data_unavailable` | `data_unavailable:{monitor}:{job}` |

## Validation performed

- Ruff lint and format: passed.
- `pytest -q`: **387 passed**, including 9 new tests in `tests/test_notifications.py`.
- SQLite upgrade → check → downgrade `a10_monitoring` → re-upgrade: passed. PostgreSQL offline SQL generated. The configured Supabase database is unreachable from this environment, so no live PostgreSQL migration was run.
